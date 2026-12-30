from django.shortcuts import render, redirect
from django.http import JsonResponse, HttpResponseForbidden, HttpResponse
from django.db.models import Q
from django.contrib.auth import get_user_model
from django.core.signing import TimestampSigner, BadSignature, SignatureExpired
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
import json
import traceback
import nepali_datetime
from datetime import timedelta
from django.urls import reverse
import logging
from types import SimpleNamespace
from sms.models import EduSession, SchoolBranch, SchoolGrade, Section, Subject, Student, StudentSession, Homework, MarkObtained, SchoolTerm, Teacher, TeacherSubjectAccess, BranchUser, LiveResult
from grihakarya.models import HomeworkEntry, HomeworkEntryAuditLog, HomeworkTemplate
from patro.models import CalendarEvent
from concerns.models import Concern


User = get_user_model()
signer = TimestampSigner(key=settings.SIMS_WEBVIEW_SIGNER_KEY, salt='')

# Nepali (BS) month names, indexed 1-12
NEPALI_MONTH_NAMES = [
    "Baisakh", "Jestha", "Asar", "Shrawan", "Bhadra", "Ashwin",
    "Kartik", "Mangsir", "Poush", "Magh", "Falgun", "Chaitra",
]


def get_current_session():
    return EduSession.objects.filter(status=True).first()


def _is_parent_term_published(term, live_result, grade_id, live_grade_list):
    return (
        term.active
        and term.status_id in (2, 3)
        and live_result is not None
        and live_result.status
        and int(grade_id) in live_grade_list
    )


def normalize_nepali_phone(phone_str):
    if not phone_str:
        return ""
    phone = str(phone_str).strip()
    if phone.startswith('+'):
        phone = phone[1:]
    if phone.startswith('00'):
        phone = phone[2:]
    if phone.startswith('977') and len(phone) > 10:
        phone = phone[3:]
    return phone


def _parse_marks_input(raw_value, maximum):
    raw_value = (raw_value or '').strip()
    if not raw_value:
        return 0, True, ''
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return raw_value, False, raw_value
    if value < 0 or value > maximum:
        return value, False, raw_value
    return value, True, raw_value


def find_webview_user(phone=None, hamro_uuid=None, username=None):
    """Resolve a Django user from the identifiers sent by the mobile app."""
    from sms.models import PlatformUserMapping
    from sso.models import HamroUserProfile

    normalized = normalize_nepali_phone(phone) if phone else ""

    # The app's uuid is cached on Teacher.external_id. SSO profiles may hold a
    # different (older) uuid, so both sources must be checked.
    if hamro_uuid:
        profile = HamroUserProfile.objects.select_related('user').filter(
            hamro_uuid=hamro_uuid
        ).first()
        if profile:
            return profile.user
        teacher = Teacher.objects.select_related('teacher').filter(
            external_id=hamro_uuid
        ).first()
        if teacher:
            return teacher.teacher

    if normalized:
        phone_variants = {
            normalized,
            f'+977{normalized}',
            f'977{normalized}',
            f'00{normalized}',
        }
        profile = HamroUserProfile.objects.select_related('user').filter(
            mobile_number__in=phone_variants
        ).first()
        if not profile and len(normalized) >= 10:
            profile = HamroUserProfile.objects.select_related('user').filter(
                mobile_number__endswith=normalized
            ).first()
        if profile:
            return profile.user

        # Platform mappings cache phone -> Hamro uuid, which is stored on the
        # teacher record. Useful when the SSO profile is missing entirely.
        mapping = PlatformUserMapping.objects.filter(
            phone_or_email__in=phone_variants
        ).first()
        if mapping and mapping.external_id:
            teacher = Teacher.objects.select_related('teacher').filter(
                external_id=mapping.external_id
            ).first()
            if teacher:
                return teacher.teacher

    if username:
        return User.objects.filter(username=username).first()
    return None


def validate_webview_token(request, expected_role):
    token = request.GET.get("token") or request.POST.get("token")
    if not token:
        return None
        
    try:
        data = signer.unsign_object(token, max_age=86400)
    except (BadSignature, SignatureExpired):
        return None
        
    if data.get("role") != expected_role:
        return None
        
    if expected_role == "parent":
        return data.get("phone")
    elif expected_role == "teacher":
        user_id = data.get("user_id")
        return User.objects.filter(id=user_id).first()
        
    return None


def parent_homework(request):
    user = validate_webview_token(request, "parent")
    if not user:
        return render(request, "webview/error.html", {
            "error_title": "Unauthorized Access",
            "error_message": "Invalid or expired token. Please reopen the page from the app."
        })
        
    phone = user  # validate_webview_token returns the phone for parent role
    
    current_session = get_current_session()
    if not current_session:
        return render(request, "webview/error.html", {
            "error_title": "Configuration Error",
            "error_message": "No active academic session configured."
        })
        
    try:
        phone_int = int(phone)
    except ValueError:
        return render(request, "webview/error.html", {
            "error_title": "Invalid Phone",
            "error_message": "Verified phone format is invalid."
        })
        
    students = Student.objects.filter(
        Q(fathers_phone=phone_int) |
        Q(mothers_phone=phone_int) |
        Q(guardian_phone=phone_int),
        status=True
    ).select_related('school')
    
    if not students.exists():
        return render(request, "webview/error.html", {
            "error_title": "No Enrolled Students",
            "error_message": f"No student profiles are linked to phone number '{phone}'."
        })
        
    selected_date_str = request.GET.get('date')
    if selected_date_str:
        try:
            parts = selected_date_str.split('-')
            selected_date = nepali_datetime.date(int(parts[0]), int(parts[1]), int(parts[2]))
        except Exception:
            selected_date = nepali_datetime.date.today()
    else:
        selected_date = nepali_datetime.date.today()
        
    student_homeworks = []
    for student in students:
        ss_qs = StudentSession.objects.filter(
            student=student,
            session=current_session,
            status=True
        ).select_related('grade', 'section')
        
        if not ss_qs.exists():
            continue
            
        ss = ss_qs.first()
        grade = ss.grade
        section = ss.section
        
        homework_qs = Homework.objects.filter(
            session=current_session,
            grade=grade,
            section=section,
            nepali_date=selected_date,
        )
        
        if not homework_qs.exists():
            hw_dict = {}
        else:
            hw_dict = json.loads(homework_qs.first().homework or "{}")
            
        subjects = Subject.objects.filter(
            Q(section=section) | Q(section__isnull=True),
            session=current_session,
            grade=grade,
            status=True
        )
                
        hw_list = []
        for sub in subjects:
            content_data = hw_dict.get(str(sub.id))
            if not content_data:
                continue
            if isinstance(content_data, str):
                hw_list.append({
                    'subject': sub.subject,
                    'entries': [{'teacher_name': None, 'text': content_data}]
                })
            elif isinstance(content_data, dict):
                entries = []
                for t_id, t_data in content_data.items():
                    if isinstance(t_data, dict) and t_data.get("text"):
                        entries.append({
                            'teacher_name': t_data.get("teacher_name"),
                            'text': t_data.get("text")
                        })
                if entries:
                    hw_list.append({
                        'subject': sub.subject,
                        'entries': entries
                    })
                    
        student_homeworks.append({
            'student': student,
            'grade': grade,
            'section': section,
            'homeworks': hw_list,
        })
        
    context = {
        'student_homeworks': student_homeworks,
        'selected_date': str(selected_date),
        'parent_phone': phone,
        'token': request.GET.get("token", ""),
        'current_session': current_session,
    }
    return render(request, "webview/parent_homework.html", context)


def parent_result(request):
    user = validate_webview_token(request, "parent")
    if not user:
        return render(request, "webview/error.html", {
            "error_title": "Unauthorized Access",
            "error_message": "Invalid or expired token. Please reopen the page from the app."
        })
        
    phone = user  # validate_webview_token returns the phone for parent role
    
    current_session = get_current_session()
    if not current_session:
        return render(request, "webview/error.html", {
            "error_title": "Configuration Error",
            "error_message": "No active academic session configured."
        })
        
    try:
        phone_int = int(phone)
    except ValueError:
        return render(request, "webview/error.html", {
            "error_title": "Invalid Phone",
            "error_message": "Verified phone format is invalid."
        })
        
    students = Student.objects.filter(
        Q(fathers_phone=phone_int) |
        Q(mothers_phone=phone_int) |
        Q(guardian_phone=phone_int),
        status=True
    ).select_related('school')
    
    if not students.exists():
        return render(request, "webview/error.html", {
            "error_title": "No Enrolled Students",
            "error_message": f"No student profiles are linked to phone number '{phone}'."
        })
        
    token = request.GET.get("token") or request.POST.get("token")
    student_results = []
    
    # Get school-wide live result settings (term + grade_list + status)
    live_result_obj = LiveResult.objects.filter(school=students.first().school).first() if students.exists() else None
    live_grade_list = []
    if live_result_obj:
        try:
            live_grade_list = json.loads(live_result_obj.grade_list or "[]")
        except Exception:
            live_grade_list = []
        
    for student in students:
        ss_qs = StudentSession.objects.filter(
            student=student,
            session=current_session,
            status=True
        ).select_related('grade', 'section')
        
        if not ss_qs.exists():
            continue
            
        ss = ss_qs.first()
        
        # Read per-grade result config (falls back to school-wide defaults if none)
        from exam.models import GradeResultConfig
        grade_config = GradeResultConfig.objects.filter(
            school=student.school,
            year=current_session,
            grade=ss.grade,
        ).first()

        # Get distinct terms for this student (from marks entered)
        term_ids = MarkObtained.objects.filter(
            student=student,
            session=current_session,
            school=student.school,
            grade=ss.grade
        ).values_list('term_id', flat=True).distinct()
        
        terms = SchoolTerm.objects.filter(id__in=term_ids).select_related('status')
        
        terms_list = []
        for term in terms:
            term_published = _is_parent_term_published(
                term, live_result_obj, ss.grade.id, live_grade_list
            )
                
            terms_list.append({
                'term': term,
                'is_published': term_published,
                'assessment_source': grade_config.assessment_source if grade_config else 'exam',
                'grading_type': grade_config.grading_type if grade_config else 0,
                'ledger_type': grade_config.ledger_type if grade_config else 1,
                'calculation_type': grade_config.calculation_type if grade_config else 'legacy',
                'detail_url': f"/webview/parent/result/detail/?token={token}&student={student.reg_no}&term={term.id}"
            })
            
        student_results.append({
            'student': student,
            'grade': ss.grade,
            'section': ss.section,
            'roll_no': ss.roll_no,
            'assessment_source': grade_config.assessment_source if grade_config else 'exam',
            'grading_type': grade_config.grading_type if grade_config else 0,
            'ledger_type': grade_config.ledger_type if grade_config else 1,
            'calculation_type': grade_config.calculation_type if grade_config else 'legacy',
            'is_published': any(t['is_published'] for t in terms_list),
            'terms': terms_list,
        })
        
    context = {
        'student_results': student_results,
        'parent_phone': phone,
        'current_session': current_session,
    }
    return render(request, "webview/parent_result.html", context)


def _build_marks_rows(subjects, aggregated_mo, has_ng):
    """Build the result_rows list used by the marks-ledger templates."""
    from exam.func import get_grade_point
    result_rows = []
    for subject in subjects:
        sub_id = subject.id
        agg = aggregated_mo.get(sub_id, {})
        if not agg:
            continue
        th_fm = agg.get('th_fm', 0)
        pr_fm = agg.get('pr_fm', 0)
        th_mo = agg.get('th_mo', 0)
        pr_mo = agg.get('pr_mo', 0)
        total_subject_mo = th_mo + pr_mo
        total_subject_fm = th_fm + pr_fm

        if th_fm > 0 and pr_fm > 0:
            th_percent = (th_mo / th_fm * 100) if th_fm else 0
            pr_percent = (pr_mo / pr_fm * 100) if pr_fm else 0
            th_grade, th_symbol, th_point = get_grade_point(th_percent)
            pr_grade, pr_symbol, pr_point = get_grade_point(pr_percent)
            total_percent = (total_subject_mo / total_subject_fm * 100) if total_subject_fm else 0
            total_grade, total_symbol, total_point = get_grade_point(total_percent)
            failed = th_point < 1.6 or pr_point < 1.6
        elif th_fm > 0:
            th_percent = (th_mo / th_fm * 100) if th_fm else 0
            th_grade, th_symbol, th_point = get_grade_point(th_percent)
            total_grade, total_symbol, total_point = th_grade, th_symbol, th_point
            failed = th_point < 1.6
        elif pr_fm > 0:
            pr_percent = (pr_mo / pr_fm * 100) if pr_fm else 0
            pr_grade, pr_symbol, pr_point = get_grade_point(pr_percent)
            total_grade, total_symbol, total_point = pr_grade, pr_symbol, pr_point
            failed = pr_point < 1.6
        else:
            continue

        result_rows.append({
            'subject': agg.get('subject', subject.subject),
            'th_fm': th_fm,
            'th_mo': round(th_mo, 1),
            'pr_fm': pr_fm,
            'pr_mo': round(pr_mo, 1),
            'total_mo': round(total_subject_mo, 1),
            'total_fm': total_subject_fm,
            'final_grade': f"{total_grade}{total_symbol}".strip(),
            'final_gp': round(total_point, 2),
            'is_absent': False,
            'failed': failed,
        })
    return result_rows


def _base_result_context(
    student, ss, term, current_session, result_rows,
    total_mo, total_fm, gpa, gpa_grade, gpa_symbol,
    has_ng, attendance, terminology, grading_type, ledger_type,
    calculation_type, assessment_source, term_list, term_acronym,
):
    """Shared context dict for the marks-ledger templates."""
    return {
        'student': student,
        'grade': ss.grade,
        'section': ss.section,
        'roll_no': ss.roll_no,
        'term': term,
        'session': current_session,
        'result_rows': result_rows,
        'grand_total_mo': round(total_mo, 1),
        'grand_total_fm': total_fm,
        'gpa': gpa,
        'gpa_grade': f"{gpa_grade}{gpa_symbol}".strip(),
        'has_ng': has_ng,
        'overall_percent': round((total_mo / total_fm * 100), 2) if total_fm > 0 else 0,
        'attendance': attendance,
        'th_short': terminology.theory_short if terminology else 'TH',
        'pr_short': terminology.practical_short if terminology else 'PR',
        'current_session': current_session,
        'grading_type': grading_type,
        'ledger_type': ledger_type,
        'calculation_type': calculation_type,
        'assessment_source': assessment_source,
        'result_type_label': 'New Grading System' if grading_type == 2 else ('Non-Graded' if grading_type == 1 else 'Legacy'),
        'ledger_type_label': 'Grade Ledger' if ledger_type == 2 else 'Marks Ledger',
        'term_list': term_list,
        'term_acronym': term_acronym,
        'is_weighted': calculation_type == 'weighted' and len(term_list) > 1,
    }


def parent_result_detail(request):
    from django.shortcuts import get_object_or_404
    from django.db.models import Q
    from exam.func import get_percentage, get_grade_point
    from exam.models import GradeFullMarks, SchoolTerminology, LiveResult
    from sms.models import Attendance
    from django.contrib.auth import get_user_model
    
    user = validate_webview_token(request, "parent")
    if not user:
        return render(request, "webview/error.html", {
            "error_title": "Unauthorized Access",
            "error_message": "Invalid or expired token. Please reopen the page from the app."
        })
        
    phone = user  # validate_webview_token returns the phone for parent role
    
    current_session = get_current_session()
    if not current_session:
        return render(request, "webview/error.html", {
            "error_title": "Configuration Error",
            "error_message": "No active academic session configured."
        })
        
    student_reg = request.GET.get("student")
    term_id = request.GET.get("term")
    
    if not student_reg or not term_id:
        return render(request, "webview/error.html", {
            "error_title": "Missing Parameters",
            "error_message": "Student and term parameters are required."
        })
    
    try:
        phone_int = int(phone)
    except ValueError:
        return render(request, "webview/error.html", {
            "error_title": "Invalid Phone",
            "error_message": "Verified phone format is invalid."
        })
    
    # Verify student belongs to this parent
    try:
        student = Student.objects.select_related('school').get(
            reg_no=student_reg,
            status=True
        )
    except Student.DoesNotExist:
        return render(request, "webview/error.html", {
            "error_title": "Student Not Found",
            "error_message": "The requested student was not found."
        })
    
    if not (student.fathers_phone == phone_int or
            student.mothers_phone == phone_int or
            student.guardian_phone == phone_int):
        return render(request, "webview/error.html", {
            "error_title": "Unauthorized",
            "error_message": "You are not authorized to view this student's results."
        })
    
    # Verify term exists and result is published
    try:
        term = SchoolTerm.objects.select_related('status').get(id=term_id)
    except SchoolTerm.DoesNotExist:
        return render(request, "webview/error.html", {
            "error_title": "Term Not Found",
            "error_message": "The requested term was not found."
        })
    
    if term.status_id not in (2, 3):
        return render(request, "webview/error.html", {
            "error_title": "Results Not Published",
            "error_message": "Results for this term are not yet published."
        })
    
    # Get student session info
    ss = StudentSession.objects.filter(
        student=student, session=current_session, status=True
    ).select_related('grade', 'section').first()

    if not ss:
        return render(request, "webview/error.html", {
            "error_title": "Enrollment Not Found",
            "error_message": "Student is not enrolled in the current session."
        })

    # Verify this grade is included in LiveResult grade_list for this school
    live_result_obj = LiveResult.objects.filter(school=student.school).first()
    try:
        live_grade_list = json.loads(live_result_obj.grade_list or "[]") if live_result_obj else []
    except Exception:
        live_grade_list = []
    if not _is_parent_term_published(term, live_result_obj, ss.grade.id, live_grade_list):
        if not live_result_obj or not live_result_obj.status:
            return render(request, "webview/error.html", {
                "error_title": "Results Not Published",
                "error_message": "Result publishing is disabled for this school."
            })
        return render(request, "webview/error.html", {
            "error_title": "Results Not Published for Your Grade",
            "error_message": f"Results for {ss.grade.grade_name} are not published for this term."
        })
    
    # Read per-grade result config (falls back to school-wide defaults if none)
    from exam.models import GradeResultConfig
    grade_config = GradeResultConfig.objects.filter(
        school=student.school,
        year=current_session,
        grade=ss.grade,
    ).first()
    
    grading_type = grade_config.grading_type if grade_config else 0
    ledger_type = grade_config.ledger_type if grade_config else 1
    calculation_type = grade_config.calculation_type if grade_config else 'legacy'
    assessment_source = grade_config.assessment_source if grade_config else 'exam'

    # Check for multi-term weighted calculation (like admin panel summary)
    from exam.models import ResultManagement
    term_calc_data = {}
    term_list = []
    term_acronym = {}
    
    if calculation_type == 'weighted':
        try:
            term_calc = ResultManagement.objects.get(
                school=student.school,
                year=current_session,
                school_term=term
            )
            term_calc_data = json.loads(term_calc.term_calculation)
            
            # Build term list from calculation (terms with weight > 0)
            for key, value in term_calc_data.items():
                if int(value) > 0:
                    try:
                        t = SchoolTerm.objects.get(id=key)
                        term_acronym[int(key)] = t.name_in_short or t.term_name[:3]
                        term_list.append(int(key))
                    except SchoolTerm.DoesNotExist:
                        continue
        except (ResultManagement.DoesNotExist, json.JSONDecodeError):
            term_calc_data = {}
            term_list = [term.id]
            term_acronym[term.id] = term.name_in_short or term.term_name[:3]
    else:
        term_list = [term.id]
        term_acronym[term.id] = term.name_in_short or term.term_name[:3]

    # Calculate results for all terms in the calculation
    from exam.func import calculate_student_result
    from panel.func import get_grade_point_from_point
    from sms.models import Subject

    subjects = Subject.objects.filter(
        branch=student.school,
        session=current_session,
        grade=ss.grade,
        status=True
    ).order_by('id')

    calc_config = {
        'grading_type': grading_type,
        'ledger_type': ledger_type,
        'calculation_type': calculation_type,
        'assessment_source': assessment_source,
    }

    # Run calculate_student_result for every term and cache results.
    # This single loop serves both the marks path and the grade-ledger path.
    per_term_results = {}
    total_mo = 0
    total_fm = 0
    cgpa_sum = 0
    cgpa_count = 0
    has_ng = False
    any_fail = False

    for t_id in term_list:
        try:
            t = SchoolTerm.objects.get(id=t_id)
            result = calculate_student_result(
                student.school,
                current_session,
                ss.grade,
                t,
                ss,
                calc_config,
            )
            per_term_results[t_id] = result
            total_mo += result['total_mo']
            total_fm += result['total_fm']
            if result['cgpa'] > 0:
                cgpa_sum += result['cgpa']
                cgpa_count += 1
            if result['fail_count'] > 0:
                any_fail = True
                has_ng = True
        except SchoolTerm.DoesNotExist:
            continue

    # Overall GPA
    gpa = 0 if has_ng or any_fail else round(cgpa_sum / cgpa_count, 2) if cgpa_count > 0 else 0
    gpa_grade, gpa_symbol = get_grade_point_from_point(float(gpa)) if gpa > 0 else ('NG', ' ')

    terminology = SchoolTerminology.objects.filter(school=student.school).first()

    attendance = Attendance.objects.filter(
        reg_no=student,
        grade=ss.grade,
        session=current_session,
        term=term,
    ).first()

    # ------------------------------------------------------------------ #
    # Route: Non-Graded system (grading_type == 1)                        #
    # ------------------------------------------------------------------ #
    if grading_type == 1:
        # Build marks rows for the NG template (same logic as before)
        aggregated_mo = {}
        for t_id, result in per_term_results.items():
            for subject in result['subjects']:
                sub_id = subject.id
                sr = result['mo_dict'][sub_id]
                if sub_id not in aggregated_mo:
                    aggregated_mo[sub_id] = {
                        'th_mo': 0, 'pr_mo': 0,
                        'th_fm': 0, 'pr_fm': 0,
                        'subject': subject.subject,
                    }
                aggregated_mo[sub_id]['th_mo'] += sr.get('th_mo', 0)
                aggregated_mo[sub_id]['pr_mo'] += sr.get('pr_mo', 0)
                aggregated_mo[sub_id]['th_fm'] = sr.get('th_fm', 0)
                aggregated_mo[sub_id]['pr_fm'] = sr.get('pr_fm', 0)

        result_rows = _build_marks_rows(subjects, aggregated_mo, has_ng)
        context = _base_result_context(
            student, ss, term, current_session, result_rows,
            total_mo, total_fm, gpa, gpa_grade, gpa_symbol,
            has_ng, attendance, terminology, grading_type, ledger_type,
            calculation_type, assessment_source, term_list, term_acronym,
        )
        return render(request, "webview/parent_result_detail_ng.html", context)

    # ------------------------------------------------------------------ #
    # Route: Grade Ledger (per-grade ledger_type == GRADE)                #
    # Follows the grade's own config so legacy and new grading both       #
    # render the grades-only sheet whenever the ledger is set to GRADE.    #
    # ------------------------------------------------------------------ #
    if ledger_type == 2:
        # The Aggregate column reflects the final term in term_list, so GPA /
        # overall grade must come from that same term (not a cross-term
        # average) to stay consistent and match the exam grade sheet.
        final_t_id = term_list[-1] if term_list else None
        final_result = per_term_results.get(final_t_id, {}) if final_t_id else {}
        grade_has_ng = final_result.get('fail_count', 0) > 0
        grade_gpa = 0 if grade_has_ng else round(float(final_result.get('cgpa', 0) or 0), 2)
        grade_gpa_grade, grade_gpa_symbol = (
            get_grade_point_from_point(float(grade_gpa)) if grade_gpa > 0 else ('NG', ' ')
        )

        grade_rows = []
        for subject in subjects:
            sub_id = subject.id

            terms_data = []
            has_any_mark = False

            for t_id in term_list:
                result = per_term_results.get(t_id, {})
                mo = result.get('mo_dict', {}).get(sub_id, {}) if result else {}
                th_g = str(mo.get('th_grade', '-')).strip() + str(mo.get('th_symbol', '')).strip()
                pr_g = str(mo.get('pr_grade', '-')).strip() + str(mo.get('pr_symbol', '')).strip()
                th_fail = mo.get('th_fail', False)
                pr_fail = mo.get('pr_fail', False)
                has_th = bool(mo.get('th_fm', 0))
                has_pr = bool(mo.get('pr_fm', 0))
                if has_th or has_pr:
                    has_any_mark = True
                terms_data.append({
                    'term_id': t_id,
                    'th': th_g if has_th else '—',
                    'pr': pr_g if has_pr else '—',
                    'th_fail': th_fail,
                    'pr_fail': pr_fail,
                    'has_th': has_th,
                    'has_pr': has_pr,
                })

            if not has_any_mark:
                continue

            # Aggregate grade from the final term's total_grade
            agg_mo = {}
            if final_t_id and final_t_id in per_term_results:
                agg_mo = per_term_results[final_t_id].get('mo_dict', {}).get(sub_id, {})
            agg_grade = str(agg_mo.get('total_grade', '-')).strip() + str(agg_mo.get('total_symbol', '')).strip()
            agg_gp = agg_mo.get('total_point', 0)
            # Failure badge follows the aggregate (final) term, like the GPA.
            agg_failed = bool(agg_mo.get('th_fail', False) or agg_mo.get('pr_fail', False))

            grade_rows.append({
                'subject': subject.subject,
                'terms': terms_data,
                'agg_grade': agg_grade,
                'agg_gp': round(float(agg_gp), 2) if agg_gp else 0,
                'failed': agg_failed,
            })

        grade_context = {
            'student': student,
            'grade': ss.grade,
            'section': ss.section,
            'roll_no': ss.roll_no,
            'term': term,
            'session': current_session,
            'grade_rows': grade_rows,
            'term_list': term_list,
            'term_acronym': term_acronym,
            # Ordered list of (t_id, acronym) for template iteration
            'term_acronym_items': [(t_id, term_acronym[t_id]) for t_id in term_list],
            'gpa': grade_gpa,
            'gpa_grade': f"{grade_gpa_grade}{grade_gpa_symbol}".strip(),
            'has_ng': grade_has_ng,
            'attendance': attendance,
            'th_short': terminology.theory_short if terminology else 'TH',
            'pr_short': terminology.practical_short if terminology else 'PR',
            'current_session': current_session,
            'grading_type': grading_type,
            'ledger_type': ledger_type,
            'calculation_type': calculation_type,
            'is_weighted': calculation_type == 'weighted' and len(term_list) > 1,
        }
        return render(request, "webview/parent_result_detail_grade.html", grade_context)

    # ------------------------------------------------------------------ #
    # Route: Legacy / Marks Ledger (default)                              #
    # ------------------------------------------------------------------ #
    aggregated_mo = {}
    for t_id, result in per_term_results.items():
        for subject in result['subjects']:
            sub_id = subject.id
            sr = result['mo_dict'][sub_id]
            if sub_id not in aggregated_mo:
                aggregated_mo[sub_id] = {
                    'th_mo': 0, 'pr_mo': 0,
                    'th_fm': 0, 'pr_fm': 0,
                    'subject': subject.subject,
                }
            aggregated_mo[sub_id]['th_mo'] += sr.get('th_mo', 0)
            aggregated_mo[sub_id]['pr_mo'] += sr.get('pr_mo', 0)
            aggregated_mo[sub_id]['th_fm'] = sr.get('th_fm', 0)
            aggregated_mo[sub_id]['pr_fm'] = sr.get('pr_fm', 0)

    result_rows = _build_marks_rows(subjects, aggregated_mo, has_ng)

    context = _base_result_context(
        student, ss, term, current_session, result_rows,
        total_mo, total_fm, gpa, gpa_grade, gpa_symbol,
        has_ng, attendance, terminology, grading_type, ledger_type,
        calculation_type, assessment_source, term_list, term_acronym,
    )
    return render(request, "webview/parent_result_detail.html", context)


def parent_attendance(request):
    """Render parent attendance webview with daily, monthly, and session views."""
    user = validate_webview_token(request, "parent")
    if not user:
        return render(request, "webview/error.html", {
            "error_title": "Unauthorized Access",
            "error_message": "Invalid or expired token. Please reopen the page from the app."
        })
        
    phone = user  # validate_webview_token returns the phone for parent role
    
    current_session = get_current_session()
    if not current_session:
        return render(request, "webview/error.html", {
            "error_title": "Configuration Error",
            "error_message": "No active academic session configured."
        })
        
    try:
        phone_int = int(phone)
    except ValueError:
        return render(request, "webview/error.html", {
            "error_title": "Invalid Phone",
            "error_message": "Verified phone format is invalid."
        })
        
    students = Student.objects.filter(
        Q(fathers_phone=phone_int) |
        Q(mothers_phone=phone_int) |
        Q(guardian_phone=phone_int),
        status=True
    ).select_related('school')
    
    if not students.exists():
        return render(request, "webview/error.html", {
            "error_title": "No Enrolled Students",
            "error_message": f"No student profiles are linked to phone number '{phone}'."
        })
    
    from attendance.models import DailyAttendance
    from attendance.views import get_holiday_dates, get_holiday_scopes, scope_is_holiday

    # View type: daily (default), monthly, or session
    view_type = request.GET.get('view', 'daily')
    # Optional Nepali date for the daily view (YYYY-MM-DD in BS)
    date_str = (request.GET.get('date') or '').strip()
    # Month selection for monthly/session views (Y-MM format)
    month_str = request.GET.get('month')  # e.g., "2081-10"
    
    # Determine the target Nepali date (daily) or month (monthly/session)
    today = nepali_datetime.date.today()
    target_date = today
    if view_type == 'daily':
        if date_str:
            try:
                parts = date_str.split('-')
                if len(parts) == 3:
                    target_date = nepali_datetime.date(int(parts[0]), int(parts[1]), int(parts[2]))
            except Exception:
                target_date = today
    elif month_str and month_str.strip():
        try:
            parts = month_str.split('-')
            if len(parts) == 2 and parts[0].strip() and parts[1].strip():
                y, m = int(parts[0]), int(parts[1])
                if 1 <= m <= 12:
                    target_date = nepali_datetime.date(y, m, 1)
        except Exception:
            target_date = today
    
    # Display as Nepali (BS) date
    bs_year = target_date.year
    bs_month = target_date.month
    bs_day = target_date.day
    selected_date_display = f"{bs_year}-{bs_month:02d}-{bs_day:02d}"
    # Nepali month navigation links (BS)
    if bs_month == 1:
        prev_month_link = f"{bs_year - 1}-12"
    else:
        prev_month_link = f"{bs_year}-{bs_month - 1:02d}"
    if bs_month == 12:
        next_month_link = f"{bs_year + 1}-01"
    else:
        next_month_link = f"{bs_year}-{bs_month + 1:02d}"
    month_link_val = f"{bs_year}-{bs_month:02d}"

    # Weekday header labels (Sunday-first, matching the Nepali calendar week)
    weekday_names = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
    # Blank cells placed before the 1st so day cells line up under the correct
    # weekday column (set by the monthly view below).
    first_weekday_index = 0

    # Display label for the selected Nepali month (e.g. "Bhadra 2083")
    month_name = f"{NEPALI_MONTH_NAMES[bs_month - 1]} {bs_year}" if 1 <= bs_month <= 12 else ""
    
    # ------------------------------------------------------------------
    # Daily view: attendance for a specific date
    # ------------------------------------------------------------------
    if view_type == 'daily':
        selected_date = target_date.to_datetime_date()
        
        # Get attendance records for the selected date
        reg_nos = [s.reg_no for s in students]
        attendance_map = {}
        if reg_nos:
            attendance_records = DailyAttendance.objects.filter(
                session=current_session,
                date=selected_date,
                reg_no__in=reg_nos,
            )
            attendance_map = {
                rec.reg_no_id: rec
                for rec in attendance_records
            }
        
        # Build student attendance data
        student_attendance = []
        for student in students:
            ss_qs = StudentSession.objects.filter(
                student=student,
                session=current_session,
                status=True
            ).select_related('grade', 'section')
            
            if not ss_qs.exists():
                continue
                
            ss = ss_qs.first()
            reg_no = student.reg_no
            rec = attendance_map.get(reg_no)
            
            is_present = True
            absent_informed = False
            remarks = ""
            
            if rec:
                is_present = rec.is_present
                absent_informed = rec.absent_informed
                remarks = rec.remarks or ""

            # A holiday declared for this class means the day is not counted.
            holiday_scopes = get_holiday_scopes(student.school, selected_date)
            is_holiday = scope_is_holiday(holiday_scopes, ss.grade_id, ss.section_id)
            
            student_attendance.append({
                'student': student,
                'grade': ss.grade,
                'section': ss.section,
                'roll_no': ss.roll_no,
                'is_present': is_present,
                'absent_informed': absent_informed,
                'remarks': remarks,
                'is_holiday': is_holiday,
            })
        
        # Daily-specific context
        navigation = {
            'prev': f"/webview/parent/attendance/?view=daily&date={((target_date - timedelta(days=1))).strftime('%Y-%m-%d')}",
            'next': f"/webview/parent/attendance/?view=daily&date={((target_date + timedelta(days=1))).strftime('%Y-%m-%d')}",
        }
        title = 'Daily Attendance'
        mode = 'daily'
    
    # ------------------------------------------------------------------
    # Monthly view: attendance for a whole month, per student
    # ------------------------------------------------------------------
    elif view_type == 'monthly':
        # Generate all valid dates in the selected Nepali month.
        # Nepali months may have 29-32 days, so probe day by day.
        all_dates = []
        for _d in range(1, 33):
            try:
                all_dates.append(nepali_datetime.date(bs_year, bs_month, _d))
            except Exception:
                break
        # Convert to datetime_date for ORM
        datetime_dates = [d.to_datetime_date() for d in all_dates]

        # Blank cells before day 1 so the calendar aligns to weekday columns
        if all_dates:
            first_weekday_index = (all_dates[0].to_datetime_date().weekday() + 1) % 7
        
        # Get all attendance records for this month across all students
        reg_nos = [s.reg_no for s in students]
        attendance_records = DailyAttendance.objects.filter(
            session=current_session,
            date__range=[datetime_dates[0], datetime_dates[-1]],
            reg_no__in=reg_nos,
        )
        
        # Build a per-student, per-date map: student.reg_no -> {date: record}
        student_attendance_map = {}
        for student in students:
            student_attendance_map[student.reg_no] = {}
        
        for rec in attendance_records:
            # rec.reg_no_id gives the reg_no string (due to to_field='reg_no')
            s_reg = rec.reg_no_id
            rec_date = rec.date
            if s_reg in student_attendance_map and rec_date:
                # Format date to YYYY-MM-DD string for key
                date_key = rec_date.strftime('%Y-%m-%d')
                student_attendance_map[s_reg][date_key] = rec
        
        # Build per-student monthly attendance data
        student_attendance = []
        for student in students:
            ss_qs = StudentSession.objects.filter(
                student=student,
                session=current_session,
                status=True
            ).select_related('grade', 'section')
            
            if not ss_qs.exists():
                continue
                
            ss = ss_qs.first()
            student_records = student_attendance_map.get(student.reg_no, {})
            
            # Days declared as holidays for this class are excluded from counts.
            holiday_dates = get_holiday_dates(
                student.school, grade=ss.grade, section=ss.section,
                start_ad=datetime_dates[0], end_ad=datetime_dates[-1],
            ) if datetime_dates else set()

            # Count present/absent/informed days
            present_count = 0
            absent_count = 0
            informed_count = 0
            total_days = len(datetime_dates) - len(holiday_dates)
            
            # Build day-by-day data for the template
            days_data = []
            for d in all_dates:
                dt = d.to_datetime_date()
                date_str = dt.strftime('%Y-%m-%d')
                if dt in holiday_dates:
                    days_data.append({
                        'date': date_str,
                        'day': d.day,
                        'weekday': weekday_names[(dt.weekday() + 1) % 7],
                        'status': 'holiday',
                        'status_text': 'Holiday',
                    })
                    continue
                rec = student_records.get(date_str)
                if rec:
                    if rec.is_present:
                        present_count += 1
                        status = 'present'
                        status_text = 'Present'
                    elif rec.absent_informed:
                        informed_count += 1
                        status = 'informed'
                        status_text = 'Absent (Informed)'
                    else:
                        absent_count += 1
                        status = 'absent'
                        status_text = 'Absent'
                else:
                    status = 'not_marked'
                    status_text = 'Not Marked'
                
                days_data.append({
                    'date': date_str,
                    'day': d.day,
                    'weekday': weekday_names[(dt.weekday() + 1) % 7],
                    'status': status,
                    'status_text': status_text,
                })
            
            student_attendance.append({
                'student': student,
                'grade': ss.grade,
                'section': ss.section,
                'roll_no': ss.roll_no,
                'present_count': present_count,
                'absent_count': absent_count,
                'informed_count': informed_count,
                'total_days': total_days,
                'days_data': days_data,
            })
        
        title = 'Monthly Attendance'
        mode = 'monthly'
        navigation = {
            'prev': f"/webview/parent/attendance/?view=monthly&month={prev_month_link}",
            'next': f"/webview/parent/attendance/?view=monthly&month={next_month_link}",
        }
    
    # ------------------------------------------------------------------
    # Session view: attendance summary for the entire session
    # ------------------------------------------------------------------
    else:  # session view
        # Determine the AD date range for the current academic session
        try:
            session_year_bs = int(str(current_session.year).strip())
        except (TypeError, ValueError):
            session_year_bs = today.year
        try:
            session_start = nepali_datetime.date(session_year_bs, 1, 1).to_datetime_date()
        except Exception:
            session_start = today.to_datetime_date()
        try:
            session_end = nepali_datetime.date(session_year_bs + 1, 1, 1).to_datetime_date() - timedelta(days=1)
        except Exception:
            session_end = today.to_datetime_date()
        if session_end > today.to_datetime_date():
            session_end = today.to_datetime_date()
        
        reg_nos = [s.reg_no for s in students]
        attendance_records = DailyAttendance.objects.filter(
            session=current_session,
            date__gte=session_start,
            date__lte=session_end,
            reg_no__in=reg_nos,
        )
        
        # Build per-student attendance summary
        student_attendance = []
        for student in students:
            ss_qs = StudentSession.objects.filter(
                student=student,
                session=current_session,
                status=True
            ).select_related('grade', 'section')
            
            if not ss_qs.exists():
                continue
                
            ss = ss_qs.first()
            student_records = attendance_records.filter(reg_no_id=student.reg_no)

            # Exclude class holidays from the session totals.
            holiday_dates = get_holiday_dates(
                student.school, grade=ss.grade, section=ss.section,
                start_ad=session_start, end_ad=session_end,
            )
            if holiday_dates:
                student_records = student_records.exclude(date__in=holiday_dates)

            present_count = student_records.filter(is_present=True).count()
            absent_count = student_records.filter(is_present=False).count()
            informed_count = student_records.filter(absent_informed=True).count()
            total_days = student_records.count()
            
            # Calculate attendance percentage
            attendance_pct = round((present_count / total_days * 100) if total_days > 0 else 0, 2) if total_days > 0 else 0
            
            student_attendance.append({
                'student': student,
                'grade': ss.grade,
                'section': ss.section,
                'roll_no': ss.roll_no,
                'present_count': present_count,
                'absent_count': absent_count,
                'informed_count': informed_count,
                'total_days': total_days,
                'attendance_pct': attendance_pct,
            })
        
        title = 'Session Attendance Summary'
        mode = 'session'
        navigation = {}
    
    context = {
        'student_attendance': student_attendance,
        'selected_date': selected_date_display,
        'parent_phone': phone,
        'token': request.GET.get("token", ""),
        'current_session': current_session,
        'view_type': view_type,
        'mode': mode,
        'title': title,
        'navigation': navigation,
        'month_link_val': month_link_val,
        'prev_month': prev_month_link,
        'next_month': next_month_link,
        'today': today,
        'today_str': today.strftime('%Y-%m-%d'),
        'weekday_names': weekday_names,
        'first_weekday_index': first_weekday_index,
        'leading_blanks': range(first_weekday_index),
        'month_name': month_name,
    }
    return render(request, "webview/parent_attendance.html", context)


# Audiences a parent should see on the shared school calendar (plus any
# school-closing holiday, which is shown regardless of audience).
PARENT_AUDIENCES = {"parents", "all"}

PARENT_WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
PARENT_WEEKDAYS_FULL = [
    "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
]


def _get_parent_students(phone):
    """Resolve the active students linked to a parent's phone number.

    Shared by the parent webviews so identity is resolved the same way as
    ``parent_homework`` / ``parent_attendance``: a signed token yields the
    parent's phone, and the phone maps back to students through the father /
    mother / guardian phone fields. Only students enrolled (``status=True``) in
    the current academic session are returned, so learners from a previous
    session never leak into the parent app. Returns ``(error, students,
    session)`` where ``error`` is a ``(title, message)`` tuple when the parent
    cannot proceed, otherwise ``None``.
    """
    current_session = get_current_session()
    if not current_session:
        return ("Configuration Error", "No active academic session configured."), None, None

    try:
        phone_int = int(phone)
    except (TypeError, ValueError):
        return ("Invalid Phone", "Verified phone format is invalid."), None, None

    students = list(
        Student.objects.filter(
            Q(fathers_phone=phone_int) |
            Q(mothers_phone=phone_int) |
            Q(guardian_phone=phone_int),
            status=True,
            studentsession__session=current_session,
            studentsession__status=True,
        ).distinct().select_related('school').order_by('school__name', 'name')
    )
    if not students:
        return (
            "No Enrolled Students",
            f"No student profiles are linked to phone number '{phone}'.",
        ), None, None

    return None, students, current_session


def _bs_month_bounds(year_bs, month_bs):
    """Return ``(last_day, first_ad, last_ad)`` for a BS (Bikram Sambat) month."""
    last_day = 1
    for d in range(1, 33):
        try:
            nepali_datetime.date(year_bs, month_bs, d)
            last_day = d
        except Exception:
            break
    first_ad = nepali_datetime.date(year_bs, month_bs, 1).to_datetime_date()
    last_ad = nepali_datetime.date(year_bs, month_bs, last_day).to_datetime_date()
    return last_day, first_ad, last_ad


def _bs_from_ad(ad_date):
    """Convert an AD ``datetime.date`` to a ``nepali_datetime.date`` (or ``None``)."""
    if not ad_date:
        return None
    try:
        return nepali_datetime.date.from_datetime_date(ad_date)
    except Exception:
        return None


def parent_calendar(request):
    """Parent-facing view of the shared school calendar (BS month grid + events)."""
    phone = validate_webview_token(request, "parent")
    if not phone:
        return render(request, "webview/error.html", {
            "error_title": "Unauthorized Access",
            "error_message": "Invalid or expired token. Please reopen the page from the app.",
        })

    error, students, current_session = _get_parent_students(phone)
    if error:
        return render(request, "webview/error.html", {
            "error_title": error[0], "error_message": error[1],
        })

    token = request.GET.get("token", "")

    today = nepali_datetime.date.today()
    try:
        y_str, m_str = (request.GET.get("month") or "").split("-")
        year_bs, month_bs = int(y_str), int(m_str)
        if not 1 <= month_bs <= 12:
            raise ValueError
    except (ValueError, AttributeError):
        year_bs, month_bs = today.year, today.month

    last_day, ad_start, ad_end = _bs_month_bounds(year_bs, month_bs)
    first_weekday_index = (ad_start.weekday() + 1) % 7  # Sunday-first

    # One calendar per school the children are enrolled in, so a parent with
    # children in multiple schools sees a separate calendar for each school.
    schools = sorted({s.school for s in students if s.school}, key=lambda sc: sc.name)

    # Colour per calendar-event type; anything that closes school reads red.
    type_colors = {
        'holiday': 'red', 'festival': 'red', 'exam': 'blue', 'meeting': 'purple',
        'activity': 'teal', 'notice': 'amber', 'milestone': 'cyan', 'other': 'gray',
    }

    today_ad = nepali_datetime.date.today().to_datetime_date()

    school_calendars = []
    for school in schools:
        events = []
        events_qs = (
            CalendarEvent.objects
            .filter(
                school=school, is_active=True,
                date_from__lte=ad_end, date_to__gte=ad_start,
            )
            .prefetch_related('audiences', 'scopes__grade', 'scopes__section')
            .order_by('date_from', 'start_time', 'title')
        )
        for ev in events_qs:
            audiences = {a.audience for a in ev.audiences.all()}
            # Parents see events aimed at parents / the whole school, and every
            # school-closing holiday (so they know the days off).
            if (audiences & PARENT_AUDIENCES) or ev.affects_attendance:
                events.append(ev)

        # Published exam papers from the exam app, shown alongside events so
        # parents see them here just like on the school calendar.
        from exam.models import ExamRoutineSlot
        slots = list(
            ExamRoutineSlot.objects
            .filter(
                routine__school=school, routine__is_published=True,
                exam_date__gte=ad_start, exam_date__lte=ad_end,
            )
            .select_related('grade', 'section')
            .order_by('exam_date', 'start_time')
        )

        # Bucket every activity by its AD date. A multi-day event (e.g. a long
        # festival holiday) is listed on each day it covers.
        day_map = {}

        for ev in events:
            bs_from = ev.nepali_date_from or _bs_from_ad(ev.date_from)
            bs_to = ev.nepali_date_to or _bs_from_ad(ev.date_to)
            range_label = ''
            if ev.date_to > ev.date_from and bs_from and bs_to:
                range_label = f"{bs_from.strftime('%d %b')} – {bs_to.strftime('%d %b')}"
            activity = {
                'kind': 'event',
                'title': ev.title,
                'type': ev.get_event_type_display(),
                'event_type': ev.event_type,
                'color': 'red' if ev.affects_attendance else type_colors.get(ev.event_type, 'gray'),
                'is_holiday': ev.affects_attendance,
                'time_label': ev.time_label,
                'scope_label': ev.scope_label,
                'description': ev.description or '',
                'range_label': range_label,
            }
            d = ev.date_from
            while d <= ev.date_to:
                if ad_start <= d <= ad_end:
                    day_map.setdefault(d, []).append(activity)
                d += timedelta(days=1)

        exams_by_date = {}
        for s in slots:
            exams_by_date.setdefault(s.exam_date, []).append(s)
        for ad_date, rows in exams_by_date.items():
            rows = sorted(rows, key=lambda r: (
                r.grade.grade_name if r.grade_id else '',
                r.start_time,
            ))
            day_map.setdefault(ad_date, []).append({
                'kind': 'exam',
                'title': 'Examination',
                'type': 'Exam',
                'event_type': 'exam',
                'color': 'blue',
                'is_holiday': False,
                'exam_rows': [{
                    'grade': r.grade.grade_name if r.grade_id else '',
                    'subject': r.subject_name,
                    'time': r.time_label,
                } for r in rows],
            })

        # Month grid — mark days that carry any activity or holiday. Each day
        # with something on it also gets a detail payload for the day modal.
        days_data = []
        day_details = {}
        for day in range(1, last_day + 1):
            ad_d = nepali_datetime.date(year_bs, month_bs, day).to_datetime_date()
            acts = day_map.get(ad_d, [])
            days_data.append({
                'day': day,
                'has_event': bool(acts),
                'is_holiday': any(a['is_holiday'] for a in acts),
                'is_today': ad_d == today_ad,
            })
            if acts:
                day_details[str(day)] = {
                    'bs_label': f"{day} {NEPALI_MONTH_NAMES[month_bs - 1]}",
                    'ad_label': ad_d.strftime('%d %b %Y'),
                    'weekday': PARENT_WEEKDAYS_FULL[(ad_d.weekday() + 1) % 7],
                    'is_holiday': any(a['is_holiday'] for a in acts),
                    'activities': acts,
                }

        # Day cards — today & upcoming first, previous kept behind a toggle.
        day_groups = []
        for ad_date in sorted(day_map):
            bs = _bs_from_ad(ad_date)
            acts = day_map[ad_date]
            day_groups.append({
                'ad_date': ad_date,
                'bs_day': bs.day if bs else ad_date.day,
                'bs_month_name': NEPALI_MONTH_NAMES[bs.month - 1] if bs else '',
                'weekday_name': PARENT_WEEKDAYS_FULL[(ad_date.weekday() + 1) % 7],
                'is_today': ad_date == today_ad,
                'is_holiday': any(a['is_holiday'] for a in acts),
                'activities': acts,
            })

        upcoming_groups = [g for g in day_groups if g['ad_date'] >= today_ad]
        past_groups = [g for g in day_groups if g['ad_date'] < today_ad]
        past_groups.reverse()

        school_calendars.append({
            'school': school,
            'days_data': days_data,
            'upcoming_groups': upcoming_groups,
            'past_groups': past_groups,
            'day_details': day_details,
            'json_id': f"day-data-{school.pk}",
        })

    # Prev / next BS month links (yyyy-mm).
    if month_bs == 1:
        prev_month, next_month = f"{year_bs - 1}-12", f"{year_bs}-02"
    elif month_bs == 12:
        prev_month, next_month = f"{year_bs}-11", f"{year_bs + 1}-01"
    else:
        prev_month = f"{year_bs}-{month_bs - 1:02d}"
        next_month = f"{year_bs}-{month_bs + 1:02d}"

    context = {
        'parent_phone': phone,
        'token': token,
        'current_session': current_session,
        'year_bs': year_bs,
        'month_bs': month_bs,
        'month_name': NEPALI_MONTH_NAMES[month_bs - 1],
        'prev_month': prev_month,
        'next_month': next_month,
        'weekday_names': PARENT_WEEKDAYS,
        'leading_blanks': range(first_weekday_index),
        'school_calendars': school_calendars,
    }
    return render(request, "webview/parent_calendar.html", context)


def parent_concerns(request):
    """Parent-facing list of recorded concerns for the parent's children.

    Teacher remarks are internal-only and are deliberately not exposed here.
    """
    phone = validate_webview_token(request, "parent")
    if not phone:
        return render(request, "webview/error.html", {
            "error_title": "Unauthorized Access",
            "error_message": "Invalid or expired token. Please reopen the page from the app.",
        })

    error, students, current_session = _get_parent_students(phone)
    if error:
        return render(request, "webview/error.html", {
            "error_title": error[0], "error_message": error[1],
        })

    token = request.GET.get("token", "")

    student_entries = []
    for student in students:
        ss = (
            StudentSession.objects
            .filter(student=student, session=current_session, status=True)
            .select_related('grade', 'section')
            .first()
        )

        concerns_qs = (
            Concern.objects
            .filter(student=student, session=current_session)
            .prefetch_related('communications')
            .order_by('-created_at')
        )
        concerns = [{
            'title': c.title,
            'description': c.description,
            'category': c.get_category_display(),
            'status': c.get_status_display(),
            'status_key': c.status,
            'created_at': c.created_at,
            'communications': [{
                'direction': comm.get_direction_display(),
                'channel': comm.get_channel_display(),
                'message': comm.message,
                'created_at': comm.created_at,
            } for comm in c.communications.all()],
        } for c in concerns_qs]

        student_entries.append({
            'student': student,
            'grade': ss.grade.grade_name if ss and ss.grade else '',
            'section': ss.section.section if ss and ss.section else '',
            'concerns': concerns,
        })

    context = {
        'parent_phone': phone,
        'token': token,
        'current_session': current_session,
        'student_entries': student_entries,
    }
    return render(request, "webview/parent_concerns.html", context)


@csrf_exempt
def generate_auth_token(request):
    if request.method != "POST":
        return JsonResponse({"error": "Only POST requests allowed"}, status=405)
        
    api_key = request.headers.get("X-API-Key")
    expected_key = getattr(settings, "WEBVIEW_API_KEY", "")
    if not api_key or api_key != expected_key:
        return JsonResponse({"error": "Unauthorized API Access"}, status=403)
        
    try:
        data = json.loads(request.body)
    except Exception:
        data = request.POST

    phone = data.get("phone")
    hamro_uuid = data.get("hamro_uuid")
    username = data.get("username")
    
    # response_data = {"exists": False, "roles": []}
    response_data = {"exists": False, "roles": [], "phone": phone, "hamro_uuid": hamro_uuid, "username": username}
    
    if phone:
        try:
            normalized_phone = normalize_nepali_phone(phone)
            phone_int = int(normalized_phone)
            parent_exists = Student.objects.filter(
                Q(fathers_phone=phone_int) |
                Q(mothers_phone=phone_int) |
                Q(guardian_phone=phone_int),
                status=True
            ).exists()
            if parent_exists:
                response_data["exists"] = True
                response_data["roles"].append("parent")
                response_data["parent_token"] = signer.sign_object({"role": "parent", "phone": str(normalized_phone)})
        except ValueError:
            pass

    # Resolve the teacher from the identifiers supplied by the app. A user can
    # be both a parent and a teacher, so these checks are independent.
    user = find_webview_user(phone=phone, hamro_uuid=hamro_uuid, username=username)
    is_teacher = bool(user and (
        Teacher.objects.filter(teacher=user).exists() or
        BranchUser.objects.filter(user=user, status=True).exists()
    ))

    if is_teacher:
        response_data["exists"] = True
        response_data["roles"].append("teacher")
        response_data["teacher_token"] = signer.sign_object({"role": "teacher", "user_id": user.id})
   
    return JsonResponse(response_data)


def teacher_attendance(request):
    """Render teacher attendance webview with robust error handling."""
    try:
        token = request.GET.get('token') or request.POST.get('token')
        user = validate_webview_token(request, "teacher")
        if not user:
            return render(request, "webview/error.html", {
                "error_title": "Unauthorized Access",
                "error_message": "Invalid or expired token. Please reopen the page from the app."
            })

        # Get current academic session
        current_session = get_current_session()
        if not current_session:
            return render(request, "webview/error.html", {
                "error_title": "Configuration Error",
                "error_message": "No active academic session configured."
            })

        # Determine admin status based on branch admin flag or superuser
        from sms.models import BranchUser
        branch_users = BranchUser.objects.filter(user=user, status=True)
        is_admin = branch_users.filter(admin_status=True).exists() or user.is_superuser

        # Schools/classes must come from subject assignments, even for admins.
        ts_access = TeacherSubjectAccess.objects.filter(
            teacher=user, session=current_session, status=True
        ).select_related('grade__school', 'grade__level', 'section', 'subject')
        if not ts_access.exists():
            return render(request, "webview/error.html", {
                "error_title": "No Subjects Assigned",
                "error_message": "You have no subjects or classes assigned. Please contact the administrator."
            })
        available_schools = sorted(
            set(t.grade.school for t in ts_access if t.grade and t.grade.school),
            key=lambda school: school.id,
        )

        if not available_schools:
            return render(request, "webview/error.html", {"error_title": "No Classes", "error_message": "You have no assigned subjects."})

        # Date selection (GET filter or POST save). DailyAttendance.date is a
        # Gregorian DateField, so keep the BS date for display and convert to AD
        # for queries/saves (same as the main attendance view).
        selected_date_str = request.GET.get('date') or request.POST.get('date')
        try:
            parts = [int(p) for p in selected_date_str.split('-')] if selected_date_str else []
        except (TypeError, ValueError):
            parts = []
        if len(parts) == 3 and 2050 <= parts[0] <= 2120:
            bs_date = nepali_datetime.date(parts[0], parts[1], parts[2])
        else:
            bs_date = nepali_datetime.date.today()
        selected_date = bs_date.to_datetime_date()
        selected_date_display = f"{bs_date.year}-{bs_date.month:02d}-{bs_date.day:02d}"

        # School selection
        school_id = request.GET.get('school_id') or request.POST.get('school_id')
        if len(available_schools) > 1 and not school_id:
            return render(request, "webview/teacher_select_school.html", {
                "schools": available_schools,
                "token": token,
                "next_url": request.path,
                "selected_date": selected_date_display,
            })

        selected_school = next(
            (school for school in available_schools if str(school.id) == str(school_id)),
            available_schools[0],
        )

        # Build the classes the teacher can use for the selected school.
        allowed_classes = {}
        for entry in ts_access:
            if not entry.grade or not entry.section or entry.grade.school_id != selected_school.id:
                continue
            key = (entry.grade_id, entry.section_id)
            meta = allowed_classes.setdefault(key, {
                'grade': entry.grade,
                'section': entry.section,
                'subjects': [],
            })
            subject_name = entry.subject.subject if entry.subject else ''
            if subject_name and subject_name not in meta['subjects']:
                meta['subjects'].append(subject_name)

        students_by_class = {}
        for key in allowed_classes:
            students_by_class[key] = StudentSession.objects.filter(
                grade_id=key[0],
                section_id=key[1],
                session=current_session,
                status=True,
            ).select_related('student', 'grade', 'section').order_by('roll_no', 'student__name')

        # Class selection happens before showing students, so only one class is marked.
        grade_id = request.GET.get('grade_id') or request.POST.get('grade_id')
        section_id = request.GET.get('section_id') or request.POST.get('section_id')
        selected_key = None
        if grade_id and section_id:
            try:
                candidate_key = (int(grade_id), int(section_id))
            except (TypeError, ValueError):
                candidate_key = None
            if candidate_key in allowed_classes:
                selected_key = candidate_key

        if selected_key is None and len(allowed_classes) == 1:
            selected_key = next(iter(allowed_classes))

        if selected_key is None:
            class_items = [
                SimpleNamespace(grade=meta['grade'], section=meta['section'])
                for meta in allowed_classes.values()
            ]
            return render(request, "webview/teacher_select_step.html", {
                "step": "class",
                "school": selected_school,
                "items": class_items,
                "token": token,
                "selected_date": selected_date_display,
            })

        selected_grade = allowed_classes[selected_key]['grade']
        selected_section = allowed_classes[selected_key]['section']
        selected_class = f"Grade {selected_grade.grade_name} - Section {selected_section.section}"

        from attendance.models import DailyAttendance, AttendanceAuditLog

        def build_attendance_map():
            reg_nos = [ss.student_id for ss in students_by_class.get(selected_key, [])]
            if not reg_nos:
                return {}
            return {
                rec.reg_no_id: rec
                for rec in DailyAttendance.objects.filter(
                    session=current_session,
                    date=selected_date,
                    reg_no__in=reg_nos,
                )
            }

        def build_grouped_ui(attendance_map):
            grouped = {}
            meta = allowed_classes[selected_key]
            rows = []
            for ss in students_by_class.get(selected_key, []):
                student = ss.student
                rec = attendance_map.get(student.reg_no)
                rows.append({
                    'student': student,
                    'reg_no': student.reg_no,
                    'roll_no': ss.roll_no,
                    'is_present': rec.is_present if rec else True,
                    'absent_informed': rec.absent_informed if rec else False,
                    'remarks': (rec.remarks or '') if rec else '',
                })
            grouped.setdefault(selected_grade.school.name, {})[selected_class] = {
                'subjects': meta['subjects'],
                'students': rows,
            }
            return grouped

        grouped_ui = build_grouped_ui(build_attendance_map())

        # POST: Save attendance
        if request.method == "POST":
            action = request.POST.get("action")

            if action == "save_attendance":
                saved = 0
                changed = 0
                notification_events = []
                g_id, s_id = selected_key
                for ss in students_by_class.get(selected_key, []):
                    reg_no = ss.student.reg_no
                    is_present = request.POST.get(f"attendance_{reg_no}") == "present"
                    informed = request.POST.get(f"informed_{reg_no}") == "yes"
                    remarks = request.POST.get(f"remarks_{reg_no}", "")

                    existing = DailyAttendance.objects.filter(
                        reg_no=ss.student,
                        date=selected_date,
                        session=current_session,
                        grade_id=g_id,
                        section_id=s_id,
                    ).first()

                    rec, created = DailyAttendance.objects.update_or_create(
                        reg_no=ss.student,
                        date=selected_date,
                        session=current_session,
                        grade_id=g_id,
                        section_id=s_id,
                        defaults={
                            'nepali_date': bs_date,
                            'is_present': is_present,
                            'absent_informed': informed,
                            'remarks': remarks,
                            'taken_by': user,
                            'school': selected_school,
                        }
                    )

                    notification_events.append({
                        'attendance': rec,
                        'previous_status': existing.is_present if existing else None,
                    })

                    if not created and existing:
                        if existing.is_present != is_present or existing.remarks != remarks or existing.absent_informed != informed:
                            AttendanceAuditLog.objects.create(
                                attendance=rec,
                                updated_by=user,
                                previous_status=existing.is_present,
                                new_status=is_present,
                                previous_remarks=existing.remarks,
                                new_remarks=remarks
                            )
                            changed += 1
                    saved += 1

                message = (
                    f"Attendance saved for {saved} students"
                    + (f" ({changed} updated)." if changed else ".")
                )
                if notification_events:
                    from attendance.notifications import send_teacher_attendance_notifications

                    notification_result = send_teacher_attendance_notifications(
                        selected_school,
                        current_session,
                        selected_grade,
                        selected_section,
                        user,
                        selected_date_display,
                        notification_events,
                    )
                    if notification_result['sent']:
                        message += (
                            f" {notification_result['sent']} attendance notification(s) sent."
                        )
                    if notification_result['failed']:
                        message += (
                            f" {notification_result['failed']} notification(s) could not be delivered."
                        )
                    if notification_result['warnings']:
                        message += " " + " ".join(notification_result['warnings'])

                return render(request, "webview/teacher_attendance.html", {
                    'is_admin': is_admin,
                    'selected_school': selected_school,
                    'available_schools': available_schools,
                    'selected_grade': selected_grade,
                    'selected_section': selected_section,
                    'selected_class': selected_class,
                    'selected_date': selected_date_display,
                    'message': message,
                    'token': token,
                    'grouped_ui': build_grouped_ui(build_attendance_map()),
                })
            elif action == "cancel":
                return redirect(request.path)

        # GET: render form with grouped UI data
        context = {
            'is_admin': is_admin,
            'selected_school': selected_school,
            'available_schools': available_schools,
            'selected_grade': selected_grade,
            'selected_section': selected_section,
            'selected_class': selected_class,
            'selected_date': selected_date_display,
            'token': token,
            'grouped_ui': grouped_ui,
            'message': "",
        }
        return render(request, "webview/teacher_attendance.html", context)

    except Exception as exc:
        import traceback
        import logging
        logger = logging.getLogger(__name__)
        logger.error("Unexpected error in teacher_attendance: %s\n%s", exc, traceback.format_exc())
        return render(request, "webview/error.html", {
            "error_title": "Server Error",
            "error_message": "An unexpected error occurred while loading the page. Please contact support."
        })
    return render(request, "webview/error.html", {"error_title": "No Content", "error_message": "Unable to load teacher attendance. Please ensure you are assigned to a school and subjects."})


def teacher_concerns(request):
    """Teacher adds remarks per student: school -> class/section -> students.

    The flow mirrors attendance/homework: pick a school, then a class the teacher
    actually teaches, then enter per-student remarks. Remarks are stored in the
    concerns app's ``Remark`` model so admins see them in the Concerns dashboard.
    """
    try:
        token = request.GET.get('token') or request.POST.get('token')
        user = validate_webview_token(request, "teacher")
        if not user:
            return render(request, "webview/error.html", {
                "error_title": "Unauthorized Access",
                "error_message": "Invalid or expired token. Please reopen the page from the app."
            })

        # Get current academic session
        current_session = get_current_session()
        if not current_session:
            return render(request, "webview/error.html", {
                "error_title": "Configuration Error",
                "error_message": "No active academic session configured."
            })

        # Determine admin status (badge only)
        from sms.models import BranchUser
        branch_users = BranchUser.objects.filter(user=user, status=True)
        is_admin = branch_users.filter(admin_status=True).exists() or user.is_superuser

        # A teacher can only remark on classes they teach, so schools and classes
        # always come from subject assignments.
        ts_access = TeacherSubjectAccess.objects.filter(
            teacher=user, session=current_session, status=True
        ).select_related('grade__school', 'grade__level', 'section', 'subject')
        if not ts_access.exists():
            return render(request, "webview/error.html", {
                "error_title": "No Subjects Assigned",
                "error_message": "You have no subjects or classes assigned. Please contact the administrator."
            })
        available_schools = sorted(
            set(t.grade.school for t in ts_access if t.grade and t.grade.school),
            key=lambda school: school.id,
        )
        if not available_schools:
            return render(request, "webview/error.html", {"error_title": "No Classes", "error_message": "You have no assigned subjects."})

        # Remark date (BS). Remark.remark_date is a NepaliDateField (stores BS).
        selected_date_str = request.GET.get('date') or request.POST.get('date')
        try:
            parts = [int(p) for p in selected_date_str.split('-')] if selected_date_str else []
        except (TypeError, ValueError):
            parts = []
        if len(parts) == 3 and 2050 <= parts[0] <= 2120:
            remark_date = nepali_datetime.date(parts[0], parts[1], parts[2])
        else:
            remark_date = nepali_datetime.date.today()
        selected_date_display = f"{remark_date.year}-{remark_date.month:02d}-{remark_date.day:02d}"

        # School selection
        school_id = request.GET.get('school_id') or request.POST.get('school_id')
        if len(available_schools) > 1 and not school_id:
            return render(request, "webview/teacher_select_school.html", {
                "schools": available_schools,
                "token": token,
                "next_url": request.path,
                "selected_date": selected_date_display,
            })
        selected_school = next(
            (school for school in available_schools if str(school.id) == str(school_id)),
            available_schools[0],
        )

        # Classes the teacher teaches in the selected school.
        allowed_classes = {}
        for entry in ts_access:
            if not entry.grade or not entry.section or entry.grade.school_id != selected_school.id:
                continue
            key = (entry.grade_id, entry.section_id)
            meta = allowed_classes.setdefault(key, {
                'grade': entry.grade,
                'section': entry.section,
                'subjects': [],
                'subject_obj': entry.subject,
            })
            subject_name = entry.subject.subject if entry.subject else ''
            if subject_name and subject_name not in meta['subjects']:
                meta['subjects'].append(subject_name)

        students_by_class = {}
        for key in allowed_classes:
            students_by_class[key] = list(
                StudentSession.objects.filter(
                    grade_id=key[0],
                    section_id=key[1],
                    session=current_session,
                    status=True,
                ).select_related('student', 'grade', 'section').order_by('roll_no', 'student__name')
            )

        # Class selection happens before students are shown.
        grade_id = request.GET.get('grade_id') or request.POST.get('grade_id')
        section_id = request.GET.get('section_id') or request.POST.get('section_id')
        selected_key = None
        if grade_id and section_id:
            try:
                candidate_key = (int(grade_id), int(section_id))
            except (TypeError, ValueError):
                candidate_key = None
            if candidate_key in allowed_classes:
                selected_key = candidate_key
        if selected_key is None and len(allowed_classes) == 1:
            selected_key = next(iter(allowed_classes))
        if selected_key is None:
            class_items = [
                SimpleNamespace(grade=meta['grade'], section=meta['section'])
                for meta in allowed_classes.values()
            ]
            return render(request, "webview/teacher_select_step.html", {
                "step": "class",
                "school": selected_school,
                "items": class_items,
                "token": token,
                "selected_date": selected_date_display,
            })

        meta = allowed_classes[selected_key]
        selected_grade = meta['grade']
        selected_section = meta['section']
        selected_class = f"Grade {selected_grade.grade_name} - Section {selected_section.section}"
        class_students = students_by_class.get(selected_key, [])

        mode = request.GET.get('mode') or request.POST.get('mode') or 'one_by_one'
        if mode not in ('one_by_one', 'batch'):
            mode = 'one_by_one'

        from concerns.models import Remark, RemarkEditLog, RemarkTemplate

        # Predefined categories (must match Remark.CATEGORY_CHOICES).
        predefined_categories = [c[0] for c in Remark.CATEGORY_CHOICES]

        # Active remark templates for this school, grouped by category.
        school_templates_qs = RemarkTemplate.objects.filter(
            school=selected_school, active=True
        ).order_by('category', 'sort_order', 'text')

        # Custom categories are any template category not in the predefined set.
        custom_categories = sorted({
            t.category for t in school_templates_qs
            if t.category not in predefined_categories
        })
        # Combined, ordered list of categories the teacher may pick from.
        category_choices = predefined_categories + custom_categories
        # Set of valid category values accepted on save (Fix B).
        valid_categories_set = set(category_choices)

        # Group templates by category for quick-lookup in the template.
        templates_by_category = {}
        for t in school_templates_qs:
            templates_by_category.setdefault(t.category, []).append(t.text)

        def build_existing_remarks():
            """Latest active remark per student for this class/date (form prefill)."""
            mapping = {}
            if class_students:
                reg_nos = [ss.student_id for ss in class_students]
                for remark in Remark.objects.filter(
                    school=selected_school,
                    student_id__in=reg_nos,
                    remark_date=remark_date,
                    active=True,
                ).order_by('created_at'):
                    mapping[remark.student_id] = remark
            return mapping

        def build_rows(existing_remarks):
            rows = []
            for ss in class_students:
                rec = existing_remarks.get(ss.student_id)
                rows.append({
                    'student': ss.student,
                    'reg_no': ss.student.reg_no,
                    'roll_no': ss.roll_no,
                    'note': (rec.note or '') if rec else '',
                    'category': rec.category if rec else 'homework',
                    'severity': rec.severity if rec else 'low',
                })
            return rows

        # POST: save remarks as Remark rows for the selected class.
        if request.method == "POST":
            action = request.POST.get("action")
            if action == "save_remarks":
                valid_severities = {s[0] for s in Remark.SEVERITY_CHOICES}
                batch_category = request.POST.get('category') or 'homework'
                batch_severity = request.POST.get('severity') or 'low'
                batch_text = (request.POST.get('batch_remarks') or '').strip()
                # Tie the remark to a subject only when the class has exactly one.
                subject_obj = meta['subject_obj'] if len(meta['subjects']) == 1 else None

                saved = 0
                for ss in class_students:
                    reg_no = ss.student.reg_no
                    if mode == 'batch':
                        text = batch_text
                        row_category = batch_category
                        row_severity = batch_severity
                    else:
                        text = (request.POST.get(f"remarks_{reg_no}") or '').strip()
                        row_category = request.POST.get(f"category_{reg_no}") or 'homework'
                        row_severity = request.POST.get(f"severity_{reg_no}") or 'low'
                    if not text:
                        continue
                    if row_category not in valid_categories_set:
                        row_category = 'homework'
                    if row_severity not in valid_severities:
                        row_severity = 'low'

                    existing = Remark.objects.filter(
                        school=selected_school,
                        student=ss.student,
                        remark_date=remark_date,
                        category=row_category,
                        subject=subject_obj,
                        active=True,
                    ).first()
                    if existing:
                        if existing.note != text or existing.severity != row_severity:
                            old_note = existing.note
                            existing.note = text
                            existing.severity = row_severity
                            existing.teacher = user
                            existing.save(update_fields=['note', 'severity', 'teacher', 'updated_at'])
                            RemarkEditLog.objects.create(
                                remark=existing, changed_by=user,
                                field='note', old_value=old_note, new_value=text,
                            )
                    else:
                        Remark.objects.create(
                            school=selected_school,
                            session=current_session,
                            student=ss.student,
                            teacher=user,
                            grade=selected_grade,
                            section=selected_section,
                            subject=subject_obj,
                            category=row_category,
                            note=text,
                            severity=row_severity,
                            remark_date=remark_date,
                            visibility='private',
                            status='open',
                            active=True,
                        )
                    saved += 1

                message = f"Remarks saved for {saved} student(s)." if saved else "No remarks to save."

            elif action == "cancel":
                return redirect(request.path)
            else:
                message = ""
        else:
            message = ""

        # GET (and after POST): render the selected class with prefilled remarks.
        context = {
            'is_admin': is_admin,
            'selected_school': selected_school,
            'selected_grade': selected_grade,
            'selected_section': selected_section,
            'selected_class': selected_class,
            'selected_date': selected_date_display,
            'subjects': meta['subjects'],
            'mode': mode,
            'message': message,
            'token': token,
            'rows': build_rows(build_existing_remarks()),
            'category_choices': category_choices,
            'templates_by_category': templates_by_category,
        }
        return render(request, "webview/teacher_concerns.html", context)

    except Exception as exc:
        import traceback
        import logging
        logger = logging.getLogger(__name__)
        logger.error("Unexpected error in teacher_concerns: %s\n%s", exc, traceback.format_exc())
        return render(request, "webview/error.html", {
            "error_title": "Server Error",
            "error_message": "An unexpected error occurred while loading the page. Please contact support."
        })
    return render(request, "webview/error.html", {"error_title": "No Content", "error_message": "Unable to load teacher concerns. Please ensure you are assigned to a school and students."})


def teacher_homework(request):
    """Render and save the teacher homework webview."""
    try:
        token = request.GET.get('token') or request.POST.get('token')
        user = validate_webview_token(request, "teacher")
        if not user:
            return render(request, "webview/error.html", {
                "error_title": "Unauthorized Access",
                "error_message": "Invalid or expired token. Please reopen the page from the app."
            })

        current_session = get_current_session()
        if not current_session:
            return render(request, "webview/error.html", {
                "error_title": "Configuration Error",
                "error_message": "No active academic session configured."
            })

        from sms.models import BranchUser
        from datetime import date as gregorian_date

        branch_users = BranchUser.objects.filter(user=user, status=True)
        is_admin = branch_users.filter(admin_status=True).exists() or user.is_superuser

        if is_admin:
            if user.is_superuser:
                available_schools = list(SchoolBranch.objects.filter(status=True))
            else:
                available_schools = [bu.school for bu in branch_users if bu.admin_status]
        else:
            ts_schools = TeacherSubjectAccess.objects.filter(
                teacher=user, session=current_session, status=True
            ).select_related('grade__school')
            if not ts_schools.exists():
                return render(request, "webview/error.html", {
                    "error_title": "No Subjects Assigned",
                    "error_message": "You have no subjects or classes assigned. Please contact the administrator."
                })
            schools_from_access = list(set(
                t.grade.school for t in ts_schools if t.grade and t.grade.school
            ))
            if branch_users:
                available_schools = list(set(schools_from_access + [bu.school for bu in branch_users]))
            else:
                available_schools = schools_from_access

        if not available_schools:
            return render(request, "webview/error.html", {
                "error_title": "No Classes",
                "error_message": "You have no assigned subjects."
            })

        school_id = request.GET.get('school_id') or request.POST.get('school_id')
        if len(available_schools) > 1 and not school_id:
            return render(request, "webview/teacher_select_school.html", {
                "schools": available_schools,
                "token": token,
                "next_url": request.path,
            })

        selected_school = next(
            (school for school in available_schools if str(school.id) == str(school_id)),
            available_schools[0],
        )

        # Homework dates are shown in BS; the Gregorian date is kept in sync for reports.
        selected_date_str = request.GET.get('date') or request.POST.get('date')
        try:
            parts = [int(p) for p in selected_date_str.split('-')] if selected_date_str else []
        except (TypeError, ValueError):
            parts = []
        if len(parts) == 3 and 2050 <= parts[0] <= 2120:
            bs_date = nepali_datetime.date(parts[0], parts[1], parts[2])
        elif len(parts) == 3:
            try:
                ad_date = gregorian_date(parts[0], parts[1], parts[2])
                bs_date = nepali_datetime.date.from_datetime_date(ad_date)
            except (TypeError, ValueError):
                bs_date = nepali_datetime.date.today()
        else:
            bs_date = nepali_datetime.date.today()
        ad_date = bs_date.to_datetime_date()
        bs_display = f"{bs_date.year}-{bs_date.month:02d}-{bs_date.day:02d}"

        ts_access = TeacherSubjectAccess.objects.filter(
            teacher=user, session=current_session, status=True
        ).select_related('grade__school', 'grade__level', 'section', 'subject')

        students_by_class = {}
        class_meta = {}
        for entry in ts_access:
            key = (entry.grade_id, entry.section_id)
            if key not in students_by_class:
                students_by_class[key] = StudentSession.objects.filter(
                    grade_id=entry.grade_id,
                    section_id=entry.section_id,
                    session=current_session,
                    status=True,
                ).select_related('student', 'grade', 'section').order_by('roll_no', 'student__name')

            if key not in class_meta:
                class_meta[key] = {
                    'school_name': entry.grade.school.name,
                    'class_name': f"Grade {entry.grade.grade_name} - Section {entry.section.section}",
                    'subjects': [],
                    'subject_keys': set(),
                }
            subject_key = entry.subject_id or 0
            if subject_key not in class_meta[key]['subject_keys']:
                class_meta[key]['subject_keys'].add(subject_key)
                class_meta[key]['subjects'].append({
                    'key': subject_key,
                    'id': entry.subject_id,
                    'name': entry.subject.subject if entry.subject else 'General',
                })

        # School-wide, subject-agnostic templates the teacher can fill in.
        school_templates = list(
            HomeworkTemplate.objects.filter(school=selected_school, is_active=True)
        )
        templates_payload = [
            {
                'id': t.id,
                'name': t.name,
                'body': t.template_text,
                'fields': t.placeholders,
            }
            for t in school_templates
        ]

        def parse_homework_json(value):
            try:
                data = json.loads(value or '{}')
            except (json.JSONDecodeError, TypeError):
                return {}
            return data if isinstance(data, dict) else {}

        def build_homework_map():
            if not class_meta:
                return {}
            return {
                (homework.grade_id, homework.section_id): homework
                for homework in Homework.objects.filter(
                    session=current_session,
                    grade_id__in=[key[0] for key in class_meta],
                    section_id__in=[key[1] for key in class_meta],
                    nepali_date=bs_date,
                )
            }

        def own_text(homework_map, key, subject_key):
            homework = homework_map.get(key)
            if not homework:
                return ''
            bucket = parse_homework_json(homework.homework).get(str(subject_key), '')
            if isinstance(bucket, str):
                return bucket
            if not isinstance(bucket, dict):
                return ''
            mine = bucket.get(str(user.id))
            if isinstance(mine, dict):
                return mine.get('text', '') or ''
            if isinstance(mine, str):
                return mine
            direct = bucket.get('text')
            if isinstance(direct, str):
                return direct
            return ''

        def build_grouped_ui(homework_map):
            grouped = {}
            for key, meta in class_meta.items():
                rows = []
                for subject in meta['subjects']:
                    rows.append({
                        'subject': subject['name'],
                        'students_count': len(students_by_class.get(key, [])),
                        'field_name': f"homework_{key[0]}_{key[1]}_{subject['key']}",
                        'text': own_text(homework_map, key, subject['key']),
                    })
                grouped.setdefault(meta['school_name'], {})[meta['class_name']] = {'subjects': rows}
            return grouped

        homework_map = build_homework_map()
        teacher_name = user.get_full_name() or user.username

        if request.method == "POST" and request.POST.get("action") == "save_homework":
            saved_classes = 0
            changed = 0

            for key, meta in class_meta.items():
                grade_id, section_id = key
                entries = []
                for subject in meta['subjects']:
                    field_name = f"homework_{grade_id}_{section_id}_{subject['key']}"
                    text = (request.POST.get(field_name) or '').replace('\r\n', '\n').strip()
                    entries.append((subject, text))

                homework = homework_map.get(key)
                if not homework and not any(text for _subject, text in entries):
                    continue

                if not homework:
                    homework = Homework(
                        session=current_session,
                        grade_id=grade_id,
                        section_id=section_id,
                        nepali_date=bs_date,
                        homework='{}',
                    )
                homework.date = ad_date
                homework.save()
                hw_dict = parse_homework_json(homework.homework)

                for subject, text in entries:
                    subject_id = subject['id']
                    if not subject_id:
                        if text:
                            hw_dict['0'] = text
                        else:
                            hw_dict.pop('0', None)
                        continue

                    subject_key = str(subject_id)
                    bucket = hw_dict.get(subject_key)
                    if isinstance(bucket, str):
                        bucket = {'legacy': {'text': bucket, 'teacher_name': 'Imported'}}
                    elif not isinstance(bucket, dict):
                        bucket = {}

                    own_key = str(user.id)
                    old_value = bucket.get(own_key)
                    if isinstance(old_value, dict):
                        old_text = old_value.get('text', '') or ''
                    elif isinstance(old_value, str):
                        old_text = old_value
                    else:
                        old_text = ''

                    if text:
                        bucket[own_key] = {'text': text, 'teacher_name': teacher_name}
                        hw_dict[subject_key] = bucket
                    else:
                        bucket.pop(own_key, None)
                        if bucket:
                            hw_dict[subject_key] = bucket
                        else:
                            hw_dict.pop(subject_key, None)

                    entry = HomeworkEntry.objects.filter(
                        homework=homework, subject_id=subject_id
                    ).first()

                    if text:
                        if entry:
                            if entry.homework_text != text:
                                HomeworkEntryAuditLog.objects.create(
                                    entry=entry,
                                    changed_by=user,
                                    old_text=entry.homework_text,
                                    new_text=text,
                                    source='webview',
                                )
                                entry.homework_text = text
                                changed += 1
                            if entry.added_by_id != user.id or entry.teacher_name != teacher_name:
                                entry.added_by = user
                                entry.teacher_name = teacher_name
                            entry.save()
                        else:
                            entry = HomeworkEntry.objects.create(
                                homework=homework,
                                subject_id=subject_id,
                                homework_text=text,
                                added_by=user,
                                teacher_name=teacher_name,
                            )
                            HomeworkEntryAuditLog.objects.create(
                                entry=entry,
                                changed_by=user,
                                old_text='',
                                new_text=text,
                                source='webview',
                            )
                            changed += 1
                    elif entry:
                        remaining = ''
                        remaining_bucket = hw_dict.get(subject_key)
                        if isinstance(remaining_bucket, dict) and remaining_bucket:
                            first = next(iter(remaining_bucket.values()))
                            if isinstance(first, dict):
                                remaining = first.get('text', '') or ''
                            elif isinstance(first, str):
                                remaining = first
                        if remaining:
                            entry.homework_text = remaining
                            entry.save(update_fields=['homework_text'])
                        else:
                            entry.delete()

                homework.homework = json.dumps(hw_dict)
                homework.save()
                saved_classes += 1

            if saved_classes:
                class_word = 'class' if saved_classes == 1 else 'classes'
                message = f"Homework saved for {saved_classes} {class_word}"
                if changed:
                    entry_word = 'entry' if changed == 1 else 'entries'
                    message += f" ({changed} subject {entry_word} updated)."
                else:
                    message += "."
            else:
                message = "No homework to save."

            return render(request, "webview/teacher_homework.html", {
                'is_admin': is_admin,
                'selected_school': selected_school,
                'available_schools': available_schools,
                'selected_date': bs_display,
                'message': message,
                'token': token,
                'homework_templates': school_templates,
                'templates_payload': templates_payload,
                'grouped_ui': build_grouped_ui(build_homework_map()),
            })

        if request.method == "POST" and request.POST.get("action") == "cancel":
            return redirect(request.path)

        return render(request, "webview/teacher_homework.html", {
            'is_admin': is_admin,
            'selected_school': selected_school,
            'available_schools': available_schools,
            'selected_date': bs_display,
            'token': token,
            'homework_templates': school_templates,
            'templates_payload': templates_payload,
            'grouped_ui': build_grouped_ui(homework_map),
            'message': "",
        })

    except Exception as exc:
        import traceback
        import logging
        logger = logging.getLogger(__name__)
        logger.error("Unexpected error in teacher_homework: %s\n%s", exc, traceback.format_exc())
        return render(request, "webview/error.html", {
            "error_title": "Server Error",
            "error_message": "An unexpected error occurred while loading the page. Please contact support."
        })


def teacher_marks(request):
    """Render teacher marks webview with school/term/class/subject selection."""
    try:
        token = request.GET.get('token') or request.POST.get('token')
        user = validate_webview_token(request, "teacher")
        if not user:
            return render(request, "webview/error.html", {
                "error_title": "Unauthorized Access",
                "error_message": "Invalid or expired token. Please reopen the page from the app."
            })

        current_session = get_current_session()
        if not current_session:
            return render(request, "webview/error.html", {
                "error_title": "Configuration Error",
                "error_message": "No active academic session configured."
            })

        from sms.models import BranchUser
        branch_users = BranchUser.objects.filter(user=user, status=True)
        is_admin = branch_users.filter(admin_status=True).exists() or user.is_superuser

        # Schools/classes must come from subject assignments, even for admins.
        ts_access = TeacherSubjectAccess.objects.filter(
            teacher=user, session=current_session, status=True
        ).select_related('grade__school', 'grade__level', 'section', 'subject')
        if not ts_access.exists():
            return render(request, "webview/error.html", {
                "error_title": "No Subjects Assigned",
                "error_message": "You have no subjects or classes assigned. Please contact the administrator."
            })
        available_schools = sorted(
            set(t.grade.school for t in ts_access if t.grade and t.grade.school),
            key=lambda school: school.id,
        )

        if not available_schools:
            return render(request, "webview/error.html", {"error_title": "No Classes", "error_message": "You have no assigned subjects."})

        selected_date_str = request.GET.get('date') or request.POST.get('date')
        try:
            parts = [int(p) for p in selected_date_str.split('-')] if selected_date_str else []
        except (TypeError, ValueError):
            parts = []
        if len(parts) == 3 and 2050 <= parts[0] <= 2120:
            bs_date = nepali_datetime.date(parts[0], parts[1], parts[2])
        else:
            bs_date = nepali_datetime.date.today()
        selected_date_display = f"{bs_date.year}-{bs_date.month:02d}-{bs_date.day:02d}"

        school_id = request.GET.get('school_id') or request.POST.get('school_id')
        if len(available_schools) > 1 and not school_id:
            return render(request, "webview/teacher_select_school.html", {
                "schools": available_schools,
                "token": token,
                "next_url": request.path,
                "selected_date": selected_date_display,
            })

        selected_school = next(
            (school for school in available_schools if str(school.id) == str(school_id)),
            available_schools[0],
        )

        # Term selection
        term_id = request.GET.get('term_id') or request.POST.get('term_id')
        if not term_id:
            terms = SchoolTerm.objects.filter(
                Q(active=True) | Q(status__value__iexact='current for marks entry'),
                school=selected_school,
                year=current_session,
            )
            return render(request, "webview/teacher_select_step.html", {
                "step": "term",
                "items": terms,
                "school": selected_school,
                "token": token,
                "selected_date": selected_date_display,
            })

        # Class and subject selection for the chosen term/school. Use the
        # assignment rows because shared subjects can have no section of their
        # own while the teacher is assigned to a specific section.
        access_entries = [
            t for t in ts_access
            if t.subject and t.grade and t.section and t.grade.school_id == selected_school.id
        ]

        if not access_entries:
            return render(request, "webview/error.html", {
                "error_title": "No Subjects Assigned",
                "error_message": "You have no subjects assigned for the selected school. Please contact the administrator."
            })

        unique_classes = []
        seen_classes = set()
        for entry in access_entries:
            key = (entry.grade_id, entry.section_id)
            if key in seen_classes:
                continue
            seen_classes.add(key)
            unique_classes.append({'grade': entry.grade, 'section': entry.section})

        grade_id = request.GET.get('grade_id') or request.POST.get('grade_id')
        section_id = request.GET.get('section_id') or request.POST.get('section_id')
        if not grade_id or not section_id:
            return render(request, "webview/teacher_select_step.html", {
                "step": "class",
                "items": unique_classes,
                "term_id": term_id,
                "school": selected_school,
                "token": token,
                "selected_date": selected_date_display,
            })

        subjects_in_class = [
            entry.subject for entry in access_entries
            if str(entry.grade_id) == str(grade_id) and str(entry.section_id) == str(section_id)
        ]
        if not subjects_in_class:
            return render(request, "webview/error.html", {
                "error_title": "Class Not Available",
                "error_message": "You are not assigned to this class. Please reopen the page from the app."
            })

        subject_id = request.GET.get('subject_id') or request.POST.get('subject_id')
        if len(subjects_in_class) == 1 or subject_id:
            final_subject_id = subject_id if subject_id else subjects_in_class[0].id
            from urllib.parse import urlencode as urlencode_params
            query = urlencode_params({
                'token': token,
                'term': term_id,
                'grade': grade_id,
                'section': section_id,
                'subject': final_subject_id,
            })
            return redirect(f"{reverse('teacher_marks_entry')}?{query}")

        return render(request, "webview/teacher_select_step.html", {
            "step": "subject",
            "items": subjects_in_class,
            "term_id": term_id,
            "grade_id": grade_id,
            "section_id": section_id,
            "school": selected_school,
            "token": token,
            "selected_date": selected_date_display,
        })

    except Exception as exc:
        import traceback
        import logging
        logger = logging.getLogger(__name__)
        logger.error("Unexpected error in teacher_marks: %s\n%s", exc, traceback.format_exc())
        return render(request, "webview/error.html", {
            "error_title": "Server Error",
            "error_message": "An unexpected error occurred while loading the page. Please contact support."
        })


def teacher_marks_entry(request):
    """Render/save the mobile marks entry form for one class, subject and term."""
    try:
        token = request.GET.get('token') or request.POST.get('token')
        user = validate_webview_token(request, "teacher")
        if not user:
            return render(request, "webview/error.html", {
                "error_title": "Unauthorized Access",
                "error_message": "Invalid or expired token. Please reopen the page from the app."
            })

        current_session = get_current_session()
        if not current_session:
            return render(request, "webview/error.html", {
                "error_title": "Configuration Error",
                "error_message": "No active academic session configured."
            })

        term_id = request.POST.get('term') or request.GET.get('term')
        grade_id = request.POST.get('grade') or request.GET.get('grade')
        section_id = request.POST.get('section') or request.GET.get('section')
        subject_id = request.POST.get('subject') or request.GET.get('subject')
        if not (term_id and grade_id and section_id and subject_id):
            return render(request, "webview/error.html", {
                "error_title": "Missing Parameters",
                "error_message": "Required parameters are missing. Please reopen the page from the app."
            })

        grade = SchoolGrade.objects.filter(
            id=grade_id, session=current_session
        ).first()
        section = Section.objects.filter(
            id=section_id, grade=grade, session=current_session
        ).first() if grade else None
        subject = Subject.objects.filter(
            id=subject_id, grade=grade, session=current_session,
            branch=grade.school, status=True,
        ).first() if grade else None
        term_exam = SchoolTerm.objects.filter(
            id=term_id, school=grade.school, year=current_session, active=True
        ).first() if grade else None
        if not (grade and section and subject and term_exam):
            return render(request, "webview/error.html", {
                "error_title": "Invalid Selection",
                "error_message": "The selected class, subject or term was not found. Please reopen the page from the app."
            })
        school = grade.school

        is_assigned = TeacherSubjectAccess.objects.filter(
            teacher=user,
            session=current_session,
            grade=grade,
            section=section,
            subject=subject,
            status=True,
        ).exists()
        if not is_assigned:
            return render(request, "webview/error.html", {
                "error_title": "Class Not Available",
                "error_message": "You are not assigned to this class or subject. Please reopen the page from the app."
            })

        students = StudentSession.objects.filter(
            session=current_session, grade=grade, section=section, status=True
        ).select_related('student').order_by('roll_no')

        from exam.models import GradeFullMarks
        fullmark = GradeFullMarks.objects.filter(
            school=school, grade=grade, session=current_session,
            term=term_exam, subject=subject,
        ).first()
        if not fullmark:
            return render(request, "webview/error.html", {
                "error_title": "Configuration Error",
                "error_message": "Full marks configuration missing for this subject."
            })

        marks_dict = {
            m.student_id: m for m in MarkObtained.objects.filter(
                school=school, grade=grade, term=term_exam,
                subject=subject, session=current_session,
            )
        }

        posted_rows = {}
        validation_error = ''
        if request.method == "POST":
            for student_session in students:
                reg_no = student_session.student.reg_no
                is_absent = request.POST.get(f"{reg_no}_absent") == "1"
                th_mo, th_valid, th_raw = _parse_marks_input(
                    request.POST.get(f"{reg_no}_th"), fullmark.th_fm
                )
                pr_mo, pr_valid, pr_raw = _parse_marks_input(
                    request.POST.get(f"{reg_no}_pr"), fullmark.pr_fm
                )
                if is_absent:
                    th_mo = pr_mo = 0
                    th_valid = pr_valid = True
                elif not th_valid or not pr_valid:
                    validation_error = (
                        'Enter whole-number marks within the maximum shown '
                        'for every student. No marks were saved.'
                    )
                posted_rows[reg_no] = {
                    'th_mo': th_mo,
                    'pr_mo': pr_mo,
                    'is_absent': is_absent,
                    'th_raw': th_raw,
                    'pr_raw': pr_raw,
                }

            if not validation_error:
                for student_session in students:
                    student = student_session.student
                    marks = posted_rows[student.reg_no]
                    MarkObtained.objects.update_or_create(
                        student=student,
                        school=school,
                        grade=grade,
                        term=term_exam,
                        subject=subject,
                        session=current_session,
                        defaults={
                            'th_mo': marks['th_mo'],
                            'pr_mo': marks['pr_mo'],
                            'is_absent': marks['is_absent'],
                        },
                    )

        new_desc = {}
        for student_session in students:
            student = student_session.student
            reg_no = student.reg_no

            if request.method == "POST":
                marks = posted_rows[reg_no]
                is_absent = marks['is_absent']
                th_mo = marks['th_mo']
                pr_mo = marks['pr_mo']
                if validation_error:
                    th_mo = marks['th_raw']
                    pr_mo = marks['pr_raw']
            else:
                mo = marks_dict.get(reg_no)
                is_absent = mo.is_absent if mo else False
                th_mo = mo.th_mo if mo else 0
                pr_mo = mo.pr_mo if mo else 0

            new_desc[reg_no] = {
                "name": student.name,
                "roll_no": student_session.roll_no,
                "th_mo": th_mo,
                "pr_mo": pr_mo,
                "is_absent": is_absent,
            }

        context = {
            "school": school,
            "term_exam": term_exam,
            "grade": grade,
            "section": section,
            "subject": subject,
            "praMarks": fullmark.pr_fm > 0,
            "fullmark": fullmark,
            "new_desc": new_desc,
            "token": token,
            "success": request.method == "POST" and not validation_error,
            "validation_error": validation_error,
        }
        return render(request, "webview/teacher_marks_form.html", context)

    except Exception as exc:
        import traceback
        import logging
        logger = logging.getLogger(__name__)
        logger.error("Unexpected error in teacher_marks_entry: %s\n%s", exc, traceback.format_exc())
        return render(request, "webview/error.html", {
            "error_title": "Server Error",
            "error_message": "An unexpected error occurred while loading the page. Please contact support."
        })
