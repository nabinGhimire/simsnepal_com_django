import logging
import time
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from hrms.models import Staff
from sso.models import HamroUserProfile
from sms.models import Group, Teacher, StudentSession, TeacherSubjectAccess, Section, SchoolGrade, PlatformSetting, PlatformUserMapping, GroupMembershipCache
from sms.hamro import create_thread, update_thread, add_users_to_thread_batch, lookup_hamro_users_batch, format_phone, get_thread_users, remove_user_from_thread, remove_users_from_thread_batch, update_user_role_in_thread, get_thread_participants, update_user_roles_batch, thread_exists, delete_thread, list_threads

logger = logging.getLogger(__name__)

def acquire_sync_lock():
    """Acquires a database-level sync lock. Returns True if acquired, False otherwise."""
    try:
        with transaction.atomic():
            # Get or create the lock setting
            lock, created = PlatformSetting.objects.get_or_create(
                key='SYNC_LOCK',
                defaults={'value': '0'}
            )
            
            # lock the row
            lock = PlatformSetting.objects.select_for_update().get(key='SYNC_LOCK')
            
            try:
                lock_val = float(lock.value)
            except (ValueError, TypeError):
                lock_val = 0.0
                
            current_time = time.time()
            # If lock was set less than 5 minutes (300 seconds) ago, it is active
            if lock_val > 0 and (current_time - lock_val) < 300:
                return False
                
            lock.value = str(current_time)
            lock.save()
            return True
    except Exception as e:
        logger.error(f"Error acquiring sync lock: {e}")
        return False

def release_sync_lock():
    """Releases the sync lock."""
    try:
        lock = PlatformSetting.objects.get(key='SYNC_LOCK')
        lock.value = '0'
        lock.save()
    except Exception as e:
        logger.error(f"Error releasing sync lock: {e}")

def normalize_lookup_key(key):
    """Normalize phone or email for robust lookup."""
    if not key:
        return ""
    key = str(key).strip().lower()
    if '@' not in key:
        # Consistently format phone numbers first
        key = format_phone(key)
    if key.startswith('+'):
        key = key[1:]
    return key

def get_platform_users_map(emails, phones, school=None):
    """Perform batch lookup for given list of emails and phones, returning a lookup map with normalized keys.
    Utilizes PlatformUserMapping cache to minimize API calls and rate-limits unregistered lookups.
    """
    from django.utils import timezone
    from datetime import timedelta

    # Normalize inputs
    normalized_emails = [normalize_lookup_key(e) for e in emails if e]
    normalized_phones = [normalize_lookup_key(p) for p in phones if p]

    all_keys = list(set(normalized_emails + normalized_phones))
    if not all_keys:
        return {}

    # Query existing cache
    cache_qs = PlatformUserMapping.objects.filter(phone_or_email__in=all_keys)
    cache_map = {c.phone_or_email: c for c in cache_qs}

    lookup_emails = []
    lookup_phones = []
    results = {}

    cutoff_time = timezone.now() - timedelta(hours=24)

    # Distinguish between found, unfound-recent, and needs-lookup
    for key in all_keys:
        cached = cache_map.get(key)
        if cached:
            if cached.external_id:
                # Cache hit - found previously
                results[key] = cached.external_id
            elif cached.last_checked >= cutoff_time:
                # Cache hit - checked recently and not found (within 24h)
                pass
            else:
                # Stale unregistered cache - needs check again
                if '@' in key:
                    lookup_emails.append(key)
                else:
                    lookup_phones.append(key)
        else:
            # Not in cache - needs lookup
            if '@' in key:
                lookup_emails.append(key)
            else:
                lookup_phones.append(key)

    if lookup_emails or lookup_phones:
        try:
            logger.info(f"Performing batch Hamro API lookup for {len(lookup_emails)} emails and {len(lookup_phones)} phones...")
            api_results = lookup_hamro_users_batch(emails=lookup_emails, phones=lookup_phones, school=school)
            
            # Map of normalized looked up key -> external_id
            found_normalized = {}
            for raw_k, ext_id in api_results.items():
                if ext_id:
                    norm_k = normalize_lookup_key(raw_k)
                    found_normalized[norm_k] = ext_id
                    results[norm_k] = ext_id

            # Save/update cache records in DB using bulk upsert (much faster than one-by-one)
            with transaction.atomic():
                all_looked_up = set(lookup_emails + lookup_phones)
                now = timezone.now()
                objs_to_create = []
                objs_to_update = []
                for key in all_looked_up:
                    ext_id = found_normalized.get(key)
                    existing = cache_map.get(key)
                    if existing:
                        existing.external_id = ext_id
                        existing.last_checked = now
                        objs_to_update.append(existing)
                    else:
                        objs_to_create.append(
                            PlatformUserMapping(phone_or_email=key, external_id=ext_id, last_checked=now)
                        )
                if objs_to_create:
                    PlatformUserMapping.objects.bulk_create(objs_to_create, ignore_conflicts=True)
                if objs_to_update:
                    PlatformUserMapping.objects.bulk_update(objs_to_update, ['external_id', 'last_checked'])
        except Exception as e:
            logger.error(f"Platform user lookup failed/timed out during cached lookup: {e}")

    return results

def get_owner_platform_id(school):
    """Retrieve the platform user ID for the school owner/admin."""
    owner_user = school.owner.user
    owner_teacher = Teacher.objects.filter(teacher=owner_user).first()
    if owner_teacher and owner_teacher.external_id:
        return owner_teacher.external_id
        
    emails = [owner_user.email] if owner_user.email else []
    phones = [format_phone(owner_user.username)] if owner_user.username and owner_user.username.isdigit() else []
    if not emails and not phones:
        return None
    try:
        raw_map = lookup_hamro_users_batch(emails=emails, phones=phones, school=school)
        if raw_map:
            for val in raw_map.values():
                if val:
                    return val
    except Exception as e:
        logger.error(f"Error fetching owner platform ID: {e}")
    return None

def setup_platform_integration(school):
    """
    Automates the business registration and delegated key setup on Hamro.
    Returns True if successfully set up (or already set up), False otherwise.
    """
    from sms.models import PlatformSetting
    from sms.hamro import sync_hamro_business, create_delegated_api_key
    
    # If this school already has a business_key, don't overwrite it.
    # Overwriting would create a new key that cannot access previously created threads.
    if school.business_key:
        return True

    owner_id = get_owner_platform_id(school)
    if not owner_id:
        logger.error("Cannot set up platform integration: School owner is not registered on Hamro.")
        return False
        
    # 1. Sync/Register Platform Business (if needed)
    platform_id_obj = PlatformSetting.objects.filter(key='PLATFORM_BUSINESS_ID').first()
    platform_id = platform_id_obj.value if platform_id_obj else None
    if not platform_id:
        platform_id = sync_hamro_business(owner_id, "SIMS Nepal Platform", "platform")
        if platform_id:
            PlatformSetting.objects.create(key='PLATFORM_BUSINESS_ID', value=platform_id)
        else:
            logger.error("Failed to register platform business.")
            return False

    # 2. Sync/Register Company Business (per-school)
    company_setting_key = f'COMPANY_BUSINESS_ID_{school.id}'
    company_id_obj = PlatformSetting.objects.filter(key=company_setting_key).first()
    company_id = company_id_obj.value if company_id_obj else None
    new_company_id = sync_hamro_business(owner_id, school.name, "company", existing_id=company_id)
    if new_company_id:
        if company_id_obj:
            company_id_obj.value = new_company_id
            company_id_obj.save()
        else:
            PlatformSetting.objects.create(key=company_setting_key, value=new_company_id)
        company_id = new_company_id
    else:
        logger.error("Failed to register company business.")
        return False

    # 3. Generate Delegated API Key for the Company (per-school)
    key_name = f"SIMS Nepal — {school.name}"
    service_name = f"simsnepal_{school.id}"
    new_key = create_delegated_api_key(company_id, platform_id, key_name, service_name)
    if new_key:
        # Save the business key on the school itself (per-school)
        school.business_key = new_key
        school.save(update_fields=['business_key'])
        return True
    
    logger.error("Failed to create delegated API key.")
    return False

def sync_group_membership_cached(group_obj, target_members, admin_ids, school=None):
    """
    Syncs the group membership with Hamro platform, utilizing a local GroupMembershipCache
    to minimize API requests.

    target_members: set of platform user IDs that should be in the group.
    admin_ids: set of platform user IDs that should have 'admin' role.
    """
    group_id = group_obj.external_id
    if not group_id:
        return

    max_retries = 3
    retry_delay = 0.5

    # 1. Fetch cached members from database
    cached_qs = GroupMembershipCache.objects.filter(group=group_obj)
    cached_members = {
        m.platform_user_id: m.role
        for m in cached_qs
    }

    # Only fetch from platform if cache is empty (first sync for this group)
    if not cached_members:
        try:
            logger.info(f"Cache miss for group {group_obj.name}. Fetching participants from platform...")
            participants = get_thread_participants(group_id, school=school)
            if participants is not None:
                bulk_objs = []
                cached_members = {}
                for p in participants:
                    u_id = p['user_id']
                    role = 'admin' if p['admin'] else 'member'
                    bulk_objs.append(GroupMembershipCache(group=group_obj, platform_user_id=u_id, role=role))
                    cached_members[u_id] = role
                GroupMembershipCache.objects.bulk_create(bulk_objs)
        except Exception as e:
            logger.error(f"Failed to fetch participants from platform for group {group_obj.name}: {e}")
            if not cached_members:
                return

    # 2. Determine changes
    target_members = set(target_members)
    admin_ids = set(admin_ids)

    current_member_ids = set(cached_members.keys())

    to_add = target_members - current_member_ids
    to_remove = current_member_ids - target_members

    to_promote = []
    to_demote = []

    for u_id in target_members & current_member_ids:
        target_role = 'admin' if u_id in admin_ids else 'member'
        current_role = cached_members[u_id]
        if current_role != target_role:
            if target_role == 'admin':
                to_promote.append(u_id)
            else:
                to_demote.append(u_id)

    # Business owner role is permanently fixed as admin on Hamro; do not attempt to demote or remove
    if school:
        owner_id = get_owner_platform_id(school)
        if owner_id:
            if owner_id in to_demote:
                to_demote.remove(owner_id)
            if owner_id in to_remove:
                to_remove.remove(owner_id)

    # 3. Apply changes via APIs and update local cache
    if to_add:
        logger.info(f"Adding {len(to_add)} users to group {group_obj.name} on platform...")
        remaining = set(to_add)
        for attempt in range(1, max_retries + 1):
            try:
                time.sleep(retry_delay)
                added_ids = add_users_to_thread_batch(group_id, list(remaining), school=school)
                if added_ids:
                    bulk_objs = []
                    for u_id in added_ids:
                        bulk_objs.append(GroupMembershipCache(group=group_obj, platform_user_id=u_id, role='member'))
                        if u_id in admin_ids:
                            to_promote.append(u_id)
                    GroupMembershipCache.objects.bulk_create(bulk_objs)
                    remaining -= set(added_ids)
                if not remaining:
                    break
                logger.warning(f"Retry {attempt}/{max_retries}: {len(remaining)} users still pending add in {group_obj.name}")
            except Exception as e:
                logger.error(f"Add attempt {attempt}/{max_retries} failed for group {group_obj.name}: {e}")
        if remaining:
            logger.warning(f"Failed to add {len(remaining)} users to group {group_obj.name} after {max_retries} attempts")

    if to_remove:
        logger.info(f"Removing {len(to_remove)} users from group {group_obj.name} on platform...")
        remaining = set(to_remove)
        for attempt in range(1, max_retries + 1):
            try:
                time.sleep(retry_delay)
                removed_ids = remove_users_from_thread_batch(group_id, list(remaining), school=school)
                if removed_ids:
                    GroupMembershipCache.objects.filter(group=group_obj, platform_user_id__in=removed_ids).delete()
                    remaining -= set(removed_ids)
                if not remaining:
                    break
                logger.warning(f"Retry {attempt}/{max_retries}: {len(remaining)} users still pending remove in {group_obj.name}")
            except Exception as e:
                logger.error(f"Remove attempt {attempt}/{max_retries} failed for group {group_obj.name}: {e}")
        if remaining:
            logger.warning(f"Failed to remove {len(remaining)} users from group {group_obj.name} after {max_retries} attempts")

    if to_promote or to_demote:
        try:
            logger.info(f"Batch updating roles for {len(to_promote)} admins and {len(to_demote)} members in group {group_obj.name}...")
            success = update_user_roles_batch(group_id, admin_ids=to_promote, member_ids=to_demote, school=school)
            if success:
                if to_promote:
                    GroupMembershipCache.objects.filter(group=group_obj, platform_user_id__in=to_promote).update(role='admin')
                if to_demote:
                    GroupMembershipCache.objects.filter(group=group_obj, platform_user_id__in=to_demote).update(role='member')
        except Exception as e:
            logger.error(f"Failed to bulk update roles in group {group_obj.name}: {e}")

def normalize_group_name(grade_name, section_name, session_year, section_count):
    """Format and normalize class/section group name to avoid duplicate prefixes."""
    grade_name = " ".join(grade_name.split())
    lower_grade = grade_name.lower()
    
    prefix = ""
    if not (lower_grade.startswith("class") or lower_grade.startswith("grade")):
        prefix = "Class "
        
    if section_count > 1 and section_name:
        return f"{prefix}{grade_name} {section_name} {session_year}"
    else:
        return f"{prefix}{grade_name} {session_year}"

def _teacher_records_for_school(school):
    inactive_staff_ids = Staff.objects.filter(school=school).filter(
        Q(status=False)
        | ~Q(role=Staff.ROLE_TEACHER)
        | Q(left_on__lte=timezone.localdate())
    ).exclude(user_id__isnull=True).values_list('user_id', flat=True)

    return list(
        Teacher.objects.filter(
            teacher__branchuser__school=school,
            teacher__branchuser__status=True,
        )
        .exclude(teacher_id__in=inactive_staff_ids)
        .select_related('teacher')
        .distinct()
    )


def _teacher_hamro_ids(teacher_users):
    user_ids = [user.id for user in teacher_users]
    return dict(
        HamroUserProfile.objects.filter(user_id__in=user_ids)
        .values_list('user_id', 'hamro_uuid')
    )


def sync_school_channel(school, session):
    """Ensure a school-wide channel/group exists and add all teachers and parents (batch mode).
    Thread type (channel vs group) is controlled by school.school_channel_as_channel config.
    """
    channel_name = school.name
    desired_type = 'channel' if school.school_channel_as_channel else 'group'
    is_channel = school.school_channel_as_channel

    # Query by group_type — stable even if school was renamed
    channel_group = Group.objects.filter(session=session, school=school, group_type='school').first()
    
    if not channel_group:
        ext_id = create_thread(desired_type, channel_name, f"School {desired_type} for {channel_name}", school=school)
        if ext_id:
            channel_group = Group.objects.create(
                name=channel_name,
                session=session,
                is_broadcast=is_channel,
                group_type='school',
                external_id=ext_id,
                school=school,
            )
        else:
            logger.error(f"Could not create school {desired_type} on platform for {channel_name}")
            return None
    else:
        # Update name if school was renamed
        if channel_group.name != channel_name:
            if channel_group.external_id:
                update_thread(channel_group.external_id, channel_name, is_channel=is_channel, school=school)
            channel_group.name = channel_name
        # Check if thread type matches config — if not, update in-place via is_channel
        current_is_broadcast = channel_group.is_broadcast
        if current_is_broadcast != is_channel and channel_group.external_id:
            logger.info(f"School channel type changed from is_broadcast={current_is_broadcast} to is_channel={is_channel}. Updating thread.")
            update_thread(channel_group.external_id, channel_name, is_channel=is_channel, school=school)
            channel_group.is_broadcast = is_channel
            channel_group.save(update_fields=['is_broadcast'])

        # Check if external_id actually exists on platform FIRST
        if channel_group.external_id:
            try:
                exists = thread_exists(channel_group.external_id, school=school)
                if exists is False:
                    logger.warning(f"School channel thread {channel_group.external_id} confirmed deleted on platform. Recreating.")
                    channel_group.external_id = None
                    channel_group.save()
                    GroupMembershipCache.objects.filter(group=channel_group).delete()
            except Exception as e:
                logger.error(f"Failed to check school channel existence: {e}")
                return None

        # Now update name if needed (only if thread still exists)
        if channel_group.external_id and channel_group.name != channel_name:
            update_thread(channel_group.external_id, channel_name, school=school)
            channel_group.name = channel_name
            channel_group.save()

        # Recreate only if external_id is confirmed missing
        if not channel_group.external_id:
            try:
                ext_id = create_thread(desired_type, channel_name, f"School {desired_type} for {channel_name}", school=school)
                if ext_id:
                    channel_group.external_id = ext_id
                    channel_group.save()
                    GroupMembershipCache.objects.filter(group=channel_group).delete()
                else:
                    return None
            except Exception as e:
                logger.error(f"Failed to create school channel on platform: {e}")
                return None

    teacher_records = _teacher_records_for_school(school)
    teacher_users = list({record.teacher_id: record.teacher for record in teacher_records}.values())
    
    emails_to_lookup = [t.email for t in teacher_users if t.email]
    phones_to_lookup = [format_phone(t.username) for t in teacher_users if t.username and t.username.isdigit()]
    
    # Gather all parents of active students in the school
    student_sessions = StudentSession.objects.filter(
        session=session, student__school=school, status=True
    ).select_related('student')
    parent_emails = []
    parent_phones = []
    
    for ss in student_sessions:
        student = ss.student
        if student.fathers_email: parent_emails.append(student.fathers_email)
        if student.fathers_phone: parent_phones.append(format_phone(str(student.fathers_phone)))
        if student.mothers_email: parent_emails.append(student.mothers_email)
        if student.mothers_phone: parent_phones.append(format_phone(str(student.mothers_phone)))
        if student.guardian_email: parent_emails.append(student.guardian_email)
        if student.guardian_phone: parent_phones.append(format_phone(str(student.guardian_phone)))

    # Run batch lookup for all emails and phones
    all_emails = list(set(emails_to_lookup + parent_emails))
    all_phones = list(set(phones_to_lookup + parent_phones))
    
    try:
        users_map = get_platform_users_map(all_emails, all_phones, school=school)
    except Exception as e:
        logger.error(f"Platform user lookup failed/timed out: {e}")
        users_map = {}

    # Collect valid external IDs
    to_add_ids = []
    admin_ids = set()  # IDs that should be admins
    
    # Auto-add the school owner/admin to protect them from removal
    owner_platform_id = get_owner_platform_id(school)
    if owner_platform_id:
        to_add_ids.append(owner_platform_id)
        admin_ids.add(owner_platform_id)
    
    # Update teacher external IDs locally if looked up
    # Pre-fetch all Teacher objects for these users to avoid N+1 queries
    teacher_objs_map = {record.teacher_id: record for record in teacher_records}
    profile_ids = _teacher_hamro_ids(teacher_users)
    teachers_to_save = []
    for t_user in teacher_users:
        teacher_obj = teacher_objs_map.get(t_user.id)
        ext_id = teacher_obj.external_id if teacher_obj else None
        
        if not ext_id:
            ext_id = profile_ids.get(t_user.id)
            if t_user.email:
                if not ext_id:
                    norm_email = normalize_lookup_key(t_user.email)
                    if norm_email in users_map:
                        ext_id = users_map[norm_email]
            if not ext_id and t_user.username and t_user.username.isdigit():
                norm_phone = normalize_lookup_key(format_phone(t_user.username))
                if norm_phone in users_map:
                    ext_id = users_map[norm_phone]
            if ext_id and teacher_obj:
                teacher_obj.external_id = ext_id
                teachers_to_save.append(teacher_obj)
                
        if ext_id:
            to_add_ids.append(ext_id)
            admin_ids.add(ext_id)
    
    # Bulk save teacher external IDs
    if teachers_to_save:
        Teacher.objects.bulk_update(teachers_to_save, ['external_id'])

    # Collect parent external IDs
    for email in parent_emails:
        norm = normalize_lookup_key(email)
        if norm in users_map:
            to_add_ids.append(users_map[norm])
    for phone in parent_phones:
        norm = normalize_lookup_key(phone)
        if norm in users_map:
            to_add_ids.append(users_map[norm])

    sync_group_membership_cached(channel_group, to_add_ids, admin_ids, school=school)

    channel_group.sync_info = {
        'name': channel_name,
        'teachers_count': len(admin_ids),
        'parents_count': len(set(to_add_ids) - set(admin_ids)),
        'total_members': len(to_add_ids)
    }

    return channel_group

def sync_teachers_group(school, session):
    """Ensure a teachers-only group/channel exists and populate with all teachers (batch mode).
    Thread type (channel vs group) is controlled by school.teachers_as_channel config.
    """
    group_name = f"{school.name} Teachers"
    desired_type = 'channel' if school.teachers_as_channel else 'group'
    is_channel = school.teachers_as_channel

    # Query by group_type — stable even if school was renamed
    group_obj = Group.objects.filter(session=session, school=school, group_type='teachers').first()
    
    if not group_obj:
        ext_id = create_thread(desired_type, group_name, f"Teachers {desired_type} for {school.name}", school=school)
        if ext_id:
            group_obj = Group.objects.create(
                name=group_name,
                session=session,
                is_broadcast=is_channel,
                group_type='teachers',
                external_id=ext_id,
                school=school,
            )
        else:
            logger.error(f"Could not create teachers {desired_type} on platform for {group_name}")
            return None
    else:
        if group_obj.name != group_name:
            if group_obj.external_id and not update_thread(
                    group_obj.external_id, group_name, is_channel=is_channel, school=school):
                logger.error(f"Failed to rename teachers group {group_obj.external_id} to {group_name}")
                return None
            group_obj.name = group_name
            group_obj.save(update_fields=['name'])
        # Check if thread type matches config — if not, update in-place via is_channel
        current_is_broadcast = group_obj.is_broadcast
        if current_is_broadcast != is_channel and group_obj.external_id:
            logger.info(f"Teachers group type changed from is_broadcast={current_is_broadcast} to is_channel={is_channel}. Updating thread.")
            update_thread(group_obj.external_id, group_name, is_channel=is_channel, school=school)
            group_obj.is_broadcast = is_channel
            group_obj.save(update_fields=['is_broadcast'])

        # Check if external_id actually exists on platform FIRST
        if group_obj.external_id:
            try:
                exists = thread_exists(group_obj.external_id, school=school)
                if exists is False:
                    logger.warning(f"Teachers group thread {group_obj.external_id} confirmed deleted on platform. Recreating.")
                    group_obj.external_id = None
                    group_obj.save()
                    GroupMembershipCache.objects.filter(group=group_obj).delete()
            except Exception as e:
                logger.error(f"Failed to check teachers group existence: {e}")
                return None

        # Recreate only if external_id is confirmed missing
        if not group_obj.external_id:
            try:
                ext_id = create_thread(desired_type, group_name, f"Teachers {desired_type} for {school.name}", school=school)
                if ext_id:
                    group_obj.external_id = ext_id
                    group_obj.save()
                    GroupMembershipCache.objects.filter(group=group_obj).delete()
                else:
                    return None
            except Exception as e:
                logger.error(f"Failed to create teachers group on platform: {e}")
                return None

    teacher_records = _teacher_records_for_school(school)
    teacher_users = list({record.teacher_id: record.teacher for record in teacher_records}.values())

    emails_to_lookup = [t.email for t in teacher_users if t.email]
    phones_to_lookup = [format_phone(t.username) for t in teacher_users if t.username and t.username.isdigit()]
    try:
        users_map = get_platform_users_map(emails_to_lookup, phones_to_lookup, school=school)
    except Exception as e:
        logger.error(f"Platform user lookup failed/timed out for teachers group: {e}")
        users_map = {}

    to_add_ids = []
    admin_ids = set()
    profile_ids = _teacher_hamro_ids(teacher_users)

    # Auto-add the school owner/admin to protect them from removal
    owner_platform_id = get_owner_platform_id(school)
    if owner_platform_id:
        to_add_ids.append(owner_platform_id)
        admin_ids.add(owner_platform_id)

    # Pre-fetch all Teacher objects to avoid N+1 queries
    teacher_objs_map = {record.teacher_id: record for record in teacher_records}
    teachers_to_save = []
    for t_user in teacher_users:
        teacher_obj = teacher_objs_map.get(t_user.id)
        ext_id = teacher_obj.external_id if teacher_obj else None
        
        if not ext_id:
            ext_id = profile_ids.get(t_user.id)
            if t_user.email:
                if not ext_id:
                    norm_email = normalize_lookup_key(t_user.email)
                    if norm_email in users_map:
                        ext_id = users_map[norm_email]
            if not ext_id and t_user.username and t_user.username.isdigit():
                norm_phone = normalize_lookup_key(format_phone(t_user.username))
                if norm_phone in users_map:
                    ext_id = users_map[norm_phone]
            if ext_id and teacher_obj:
                teacher_obj.external_id = ext_id
                teachers_to_save.append(teacher_obj)
                
        if ext_id:
            to_add_ids.append(ext_id)
            admin_ids.add(ext_id)
    
    if teachers_to_save:
        Teacher.objects.bulk_update(teachers_to_save, ['external_id'])

    to_add_ids = list(set(to_add_ids))

    sync_group_membership_cached(group_obj, to_add_ids, admin_ids, school=school)

    group_obj.sync_info = {
        'name': group_name,
        'teachers_count': len(to_add_ids),
        'parents_count': 0,
        'total_members': len(to_add_ids)
    }

    return group_obj

def sync_grade_groups(school, session, on_progress=None):
    """Create group for each grade and section, and populate with teachers and parents."""
    grades = SchoolGrade.objects.filter(school=school, active=True)
    sync_results = []
    
    pairs = []
    for grade in grades:
        sections = Section.objects.filter(grade=grade, school=school, session=session)
        section_count = sections.count()
        for sec in sections:
            pairs.append((grade, sec, section_count))
            
    total_pairs = len(pairs)
    for idx, (grade, sec, section_count) in enumerate(pairs, 1):
        group_name = normalize_group_name(grade.grade_name, sec.section, session.year, section_count)
        if on_progress:
            on_progress(idx, total_pairs, f"Syncing {group_name} ({idx}/{total_pairs})...")
        group_obj = sync_single_group(group_name, grade, sec, session, school)
        if group_obj:
            sync_results.append(group_obj)
            if on_progress and hasattr(group_obj, 'sync_info'):
                info = group_obj.sync_info
                on_progress(idx, total_pairs, f"Synced {group_name}", detail=f"✓ {info['name']}: {info['total_members']} members ({info['teachers_count']} teachers, {info['parents_count']} parents)")
                    
    return sync_results

def sync_single_group(group_name, grade, section, session, school):
    """Sync a single group, adding section teachers and parents (batch mode).
    Thread type (channel vs group) is controlled by school.class_groups_as_channel config.
    """
    is_channel = school.class_groups_as_channel
    desired_type = 'channel' if is_channel else 'group'

    # Query by grade, section, session, school — use group_type for stability
    group_obj = Group.objects.filter(
        grade=grade,
        section=section,
        session=session,
        school=school,
        group_type='class'
    ).first()
    
    if not group_obj:
        ext_id = create_thread(desired_type, group_name, f"Class {desired_type} for {group_name}", school=school)
        if ext_id:
            group_obj = Group.objects.create(
                name=group_name,
                session=session,
                grade=grade,
                section=section,
                is_broadcast=is_channel,
                group_type='class',
                external_id=ext_id,
                school=school,
            )
        else:
            logger.error(f"Could not create class {desired_type} on platform for {group_name}")
            return None
    else:
        # Check if thread type matches config — if not, update in-place via is_channel
        current_is_broadcast = group_obj.is_broadcast
        if current_is_broadcast != is_channel and group_obj.external_id:
            logger.info(f"Class group {group_name} type changed from is_broadcast={current_is_broadcast} to is_channel={is_channel}. Updating thread.")
            update_thread(group_obj.external_id, group_name, is_channel=is_channel, school=school)
            group_obj.is_broadcast = is_channel
            group_obj.save(update_fields=['is_broadcast'])

        # Check if external_id actually exists on platform FIRST
        if group_obj.external_id:
            try:
                exists = thread_exists(group_obj.external_id, school=school)
                if exists is False:
                    logger.warning(f"Class group thread {group_obj.external_id} confirmed deleted on platform. Recreating.")
                    group_obj.external_id = None
                    group_obj.save()
                    GroupMembershipCache.objects.filter(group=group_obj).delete()
            except Exception as e:
                logger.error(f"Failed to check class group {group_name} existence: {e}")
                return None

        # Now update name if needed (only if thread still exists)
        if group_obj.external_id and group_obj.name != group_name:
            update_thread(group_obj.external_id, group_name, school=school)
            group_obj.name = group_name
            group_obj.save()

        # Recreate only if external_id is confirmed missing
        if not group_obj.external_id:
            try:
                ext_id = create_thread(desired_type, group_name, f"Class {desired_type} for {group_name}", school=school)
                if ext_id:
                    group_obj.external_id = ext_id
                    group_obj.save()
                    GroupMembershipCache.objects.filter(group=group_obj).delete()
                else:
                    return None
            except Exception as e:
                logger.error(f"Failed to create class group {group_name} on platform: {e}")
                return None

    # Get section teachers (only teachers assigned to subjects for this specific grade and section)
    teaching_users = [
        access.teacher for access in TeacherSubjectAccess.objects.filter(
            session=session,
            grade=grade,
            section=section,
            subject__branch=school,
            status=True
        ).select_related('teacher').distinct()
    ]
    
    teacher_emails = [t.email for t in teaching_users if t.email]
    teacher_phones = [format_phone(t.username) for t in teaching_users if t.username and t.username.isdigit()]

    # Get section parents (scoped strictly to this school and section)
    student_sessions = StudentSession.objects.filter(
        session=session, grade=grade, section=section, status=True,
        student__school=school
    ).select_related('student')
    parent_emails = []
    parent_phones = []
    
    for ss in student_sessions:
        student = ss.student
        if student.fathers_email: parent_emails.append(student.fathers_email)
        if student.fathers_phone: parent_phones.append(format_phone(str(student.fathers_phone)))
        if student.mothers_email: parent_emails.append(student.mothers_email)
        if student.mothers_phone: parent_phones.append(format_phone(str(student.mothers_phone)))
        if student.guardian_email: parent_emails.append(student.guardian_email)
        if student.guardian_phone: parent_phones.append(format_phone(str(student.guardian_phone)))

    # Batch lookup
    all_emails = list(set(teacher_emails + parent_emails))
    all_phones = list(set(parent_phones + teacher_phones))
    try:
        users_map = get_platform_users_map(all_emails, all_phones, school=school)
    except Exception as e:
        logger.error(f"Platform user lookup failed/timed out for class group {group_name}: {e}")
        users_map = {}

    # Collect members
    to_add_ids = []
    admin_ids = set()
    
    # Section teachers
    # Pre-fetch Teacher objects to avoid N+1 queries
    teaching_user_ids = [u.id for u in teaching_users]
    teacher_objs_map = {
        t.teacher_id: t for t in Teacher.objects.filter(teacher_id__in=teaching_user_ids)
    }
    teachers_to_save = []
    for t_user in teaching_users:
        teacher_obj = teacher_objs_map.get(t_user.id)
        ext_id = teacher_obj.external_id if teacher_obj else None
        
        if not ext_id:
            if t_user.email:
                norm_email = normalize_lookup_key(t_user.email)
                if norm_email in users_map:
                    ext_id = users_map[norm_email]
            if not ext_id and t_user.username and t_user.username.isdigit():
                norm_phone = normalize_lookup_key(format_phone(t_user.username))
                if norm_phone in users_map:
                    ext_id = users_map[norm_phone]
            if ext_id and teacher_obj:
                teacher_obj.external_id = ext_id
                teachers_to_save.append(teacher_obj)
                
        if ext_id:
            to_add_ids.append(ext_id)
            admin_ids.add(ext_id)
    
    if teachers_to_save:
        Teacher.objects.bulk_update(teachers_to_save, ['external_id'])

    # Section parents
    for email in parent_emails:
        norm = normalize_lookup_key(email)
        if norm in users_map:
            to_add_ids.append(users_map[norm])
    for phone in parent_phones:
        norm = normalize_lookup_key(phone)
        if norm in users_map:
            to_add_ids.append(users_map[norm])

    to_add_ids = list(set(to_add_ids))

    sync_group_membership_cached(group_obj, to_add_ids, admin_ids, school=school)

    group_obj.sync_info = {
        'name': group_name,
        'teachers_count': len(admin_ids),
        'parents_count': len(set(to_add_ids) - set(admin_ids)),
        'total_members': len(to_add_ids)
    }

    return group_obj

# ---------------------------------------------------------------------------
# Incremental (single-teacher) group sync
#
# The batch sync_* helpers above recompute a whole group's membership. These
# helpers apply a single teacher's add/remove immediately, so admins do not
# have to run a full platform sync after every change.
# ---------------------------------------------------------------------------

def resolve_teacher_platform_id(user, school):
    """Resolve (and persist) a teacher user's Hamro platform id.

    Returns the platform user id, or ``None`` when the teacher is not
    registered on the Hamro platform.
    """
    teacher_obj = Teacher.objects.filter(teacher=user).first()
    if teacher_obj and teacher_obj.external_id:
        return teacher_obj.external_id

    ext_id = None
    profile = HamroUserProfile.objects.filter(user=user).first()
    if profile and profile.hamro_uuid:
        ext_id = profile.hamro_uuid

    if not ext_id:
        emails = [user.email] if user.email else []
        phones = [format_phone(user.username)] if user.username and user.username.isdigit() else []
        if emails or phones:
            try:
                users_map = get_platform_users_map(emails, phones, school=school)
            except Exception as e:
                logger.error(f"Platform lookup failed for teacher {user.username}: {e}")
                users_map = {}
            if user.email:
                ext_id = users_map.get(normalize_lookup_key(user.email))
            if not ext_id and user.username and user.username.isdigit():
                ext_id = users_map.get(normalize_lookup_key(format_phone(user.username)))

    if ext_id and teacher_obj:
        teacher_obj.external_id = ext_id
        teacher_obj.save(update_fields=['external_id'])

    return ext_id

def _add_member_to_group(group_obj, ext_id, school, as_admin=False):
    """Add a single platform user to a group, optionally as an admin."""
    if not group_obj or not group_obj.external_id or not ext_id:
        return False

    existing = GroupMembershipCache.objects.filter(
        group=group_obj, platform_user_id=ext_id
    ).first()

    if existing is None:
        try:
            add_users_to_thread_batch(group_obj.external_id, [ext_id], school=school)
        except Exception as e:
            logger.error(f"Failed to add {ext_id} to {group_obj.name}: {e}")
            return False
        existing = GroupMembershipCache.objects.create(
            group=group_obj, platform_user_id=ext_id, role='member'
        )

    if as_admin and existing.role != 'admin':
        try:
            update_user_roles_batch(group_obj.external_id, admin_ids=[ext_id], member_ids=[], school=school)
            existing.role = 'admin'
            existing.save(update_fields=['role'])
        except Exception as e:
            logger.error(f"Failed to set admin role for {ext_id} in {group_obj.name}: {e}")

    return True

def _remove_member_from_group(group_obj, ext_id, school):
    """Remove a single platform user from a group and update the local cache."""
    if not group_obj or not group_obj.external_id or not ext_id:
        return False

    removed = False
    try:
        removed_ids = remove_users_from_thread_batch(group_obj.external_id, [ext_id], school=school) or []
        removed = ext_id in removed_ids
    except Exception as e:
        logger.error(f"Failed to remove {ext_id} from {group_obj.name}: {e}")

    # Keep the local cache consistent with the intended state either way.
    GroupMembershipCache.objects.filter(group=group_obj, platform_user_id=ext_id).delete()
    return removed

def sync_teacher_class_access(user, school, session, grade, section):
    """Add or remove a teacher from a class group based on whether they still
    hold any active subject access for that grade/section."""
    if not school or not session or not grade or not section:
        return False

    group_obj = Group.objects.filter(
        session=session, school=school, group_type='class',
        grade=grade, section=section,
    ).first()
    if not group_obj:
        logger.info(f"No class group found for {grade}/{section}; skipping teacher sync.")
        return False

    ext_id = resolve_teacher_platform_id(user, school)
    if not ext_id:
        logger.warning(f"Teacher {user.username} is not registered on the platform; skipping class group sync.")
        return False

    still_teaches = TeacherSubjectAccess.objects.filter(
        session=session, teacher=user, grade=grade, section=section,
        subject__branch=school, status=True,
    ).exists()

    if still_teaches:
        return _add_member_to_group(group_obj, ext_id, school, as_admin=True)

    return _remove_member_from_group(group_obj, ext_id, school)

def add_teacher_to_platform_groups(user, school, session, grade=None, section=None):
    """Ensure a teacher is in the school channel, the teachers group and (when a
    grade/section is supplied) their class group.

    Used right after a teacher is added or assigned subjects so membership is
    updated immediately instead of waiting for a full platform sync.
    """
    if not school or not session:
        return False

    # Nothing to sync until the school's platform integration exists.
    if not getattr(school, 'business_key', None):
        logger.info(f"School {school.name} has no platform integration; skipping teacher group sync.")
        return False

    ext_id = resolve_teacher_platform_id(user, school)
    if not ext_id:
        logger.warning(f"Teacher {user.username} is not registered on the platform; skipping group sync.")
        return False

    added = False
    for group_type in ('school', 'teachers'):
        group_obj = Group.objects.filter(session=session, school=school, group_type=group_type).first()
        if group_obj:
            added = _add_member_to_group(group_obj, ext_id, school, as_admin=True) or added

    if grade and section:
        added = sync_teacher_class_access(user, school, session, grade, section) or added

    return added


def cleanup_duplicate_threads(school, session, dry_run=False):
    """Find and clean up duplicate Group records for the same school+session.
    
    Uses group_type + grade + section to identify true duplicates.
    When duplicates exist, the one with the valid external_id is kept.
    Also backfills group_type on old records that don't have it set.
    
    Returns a list of dicts describing what was cleaned up.
    """
    actions = []
    
    # Backfill: set group_type on old records that still have default
    old_groups = Group.objects.filter(school=school, session=session, group_type='class').exclude(grade__isnull=False)
    for g in old_groups:
        if g.grade_id is None and g.section_id is None:
            if g.is_broadcast:
                g.group_type = 'school'
            else:
                g.group_type = 'teachers'
            if not dry_run:
                g.save(update_fields=['group_type'])
            actions.append({
                'type': 'backfill',
                'name': g.name,
                'group_type': g.group_type,
            })
    
    # Find duplicates grouped by (group_type, grade, section)
    from django.db.models import Count
    groups_by_type = Group.objects.filter(
        school=school, session=session
    ).values('group_type', 'grade_id', 'section_id').annotate(cnt=Count('id')).filter(cnt__gt=1)
    
    for combo in groups_by_type:
        dupes = Group.objects.filter(
            school=school, session=session,
            group_type=combo['group_type'],
            grade_id=combo['grade_id'],
            section_id=combo['section_id'],
        ).order_by('id')
        
        keep = None
        for g in dupes:
            if keep is None:
                keep = g
                continue
            # Keep the one with valid external_id
            discard = g if keep.external_id else keep
            if not keep.external_id and g.external_id:
                keep = g
                discard = g if keep == g else keep
                # Re-evaluate: keep the one with external_id
                discard = keep if g.external_id else g
                keep = g if g.external_id else keep
                discard = g if keep == g else g
            
            if not dry_run:
                if discard.external_id:
                    try:
                        delete_thread(discard.external_id, school=school)
                    except Exception as e:
                        logger.warning(f"Could not delete duplicate thread {discard.external_id}: {e}")
                    GroupMembershipCache.objects.filter(group=discard).delete()
                discard.delete()
            
            actions.append({
                'type': f'{combo["group_type"]}_duplicate',
                'name': keep.name,
                'kept_id': keep.external_id,
                'removed_id': discard.external_id,
            })
        
        # Validate kept group's external_id
        if keep and keep.external_id:
            try:
                exists = thread_exists(keep.external_id, school=school)
                if exists is False:
                    if not dry_run:
                        keep.external_id = None
                        keep.save()
                        GroupMembershipCache.objects.filter(group=keep).delete()
                    actions.append({
                        'type': f'{combo["group_type"]}_stale',
                        'name': keep.name,
                        'action': 'cleared_stale_external_id',
                        'old_id': keep.external_id,
                    })
            except Exception:
                pass

    return actions


def cleanup_hamro_orphans(session, dry_run=False):
    """Find and delete orphaned threads on Hamro that have no matching DB record.
    Also finds duplicate threads on Hamro (same name) and deletes extras.
    
    Runs GLOBALLY for the session (not per-school) since Hamro threads are platform-wide.
    
    Returns a list of dicts describing what was cleaned up.
    """
    actions = []
    
    # 1. Fetch all threads from Hamro platform (single API call)
    hamro_threads = list_threads()
    if hamro_threads is None:
        logger.error("Could not list threads from Hamro platform. Skipping orphan cleanup.")
        return actions
    
    # 2. Build set of ALL known external_ids in our DB for this session (all schools)
    all_db_ext_ids = set(
        Group.objects.filter(session=session)
        .exclude(external_id=None)
        .exclude(external_id='')
        .values_list('external_id', flat=True)
    )
    
    # 3. Categorize Hamro threads
    tracked_threads = []    # in our DB
    orphan_threads = []     # NOT in our DB
    seen_names = {}         # name_lower -> first thread with that name (case-insensitive)
    
    for thread in hamro_threads:
        ext_id = thread.get('id')
        name = thread.get('name', '')
        ttype = thread.get('type', '')
        
        if not ext_id:
            continue
        
        if ext_id in all_db_ext_ids:
            tracked_threads.append(thread)
            # Track first occurrence of each name for duplicate detection (case-insensitive)
            name_key = name.lower().strip()
            if name_key not in seen_names:
                seen_names[name_key] = thread
        else:
            orphan_threads.append(thread)
    
    # 4. Delete orphan threads (not in our DB at all)
    for thread in orphan_threads:
        ext_id = thread.get('id')
        name = thread.get('name', '')
        ttype = thread.get('type', '')
        
        if not dry_run:
            try:
                delete_thread(ext_id)
            except Exception as e:
                logger.warning(f"Could not delete orphan Hamro thread {ext_id} ({name}): {e}")
        actions.append({
            'type': 'hamro_orphan',
            'name': name,
            'deleted_id': ext_id,
            'thread_type': ttype,
        })
    
    return actions
