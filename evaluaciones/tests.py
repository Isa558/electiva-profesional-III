import csv
from importlib import import_module
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from rest_framework.test import APIClient

from .models import AnswerOption, Attempt, Category, Question, Quiz, Role, UserProfile
from .views import validate_import_rows

User = get_user_model()


class EvaluationApiTests(TestCase):
    def setUp(self):
        self.admin_role = Role.objects.get(slug='administrador')
        self.student_role = Role.objects.get(slug='estudiante')
        self.admin = User.objects.create_user('admin-demo', password='Admin-demo-123!')
        UserProfile.objects.create(user=self.admin, role=self.admin_role)
        self.student = User.objects.create_user('student-demo', password='Student-demo-123!')
        UserProfile.objects.create(user=self.student, role=self.student_role)
        self.other_student = User.objects.create_user('other-demo', password='Other-demo-123!')
        UserProfile.objects.create(user=self.other_student, role=self.student_role)
        self.category = Category.objects.create(name='Matemáticas', competency='Razonamiento cuantitativo')
        self.question = Question.objects.create(
            category=self.category,
            competency='Razonamiento cuantitativo',
            stem='¿Cuánto es 2 + 2?',
            default_score=Decimal('2.00'),
        )
        self.correct_option = AnswerOption.objects.create(question=self.question, letter='A', text='4', is_correct=True)
        AnswerOption.objects.create(question=self.question, letter='B', text='5')
        self.quiz = Quiz.objects.create(
            title='Prueba de matemáticas',
            description='Evaluación de prueba',
            opens_at=timezone.now() - timedelta(minutes=5),
            closes_at=timezone.now() + timedelta(hours=1),
            duration_minutes=30,
            attempts_allowed=2,
            max_grade=Decimal('5.00'),
            is_active=True,
        )
        self.quiz.questions.add(self.question)
        self.client = APIClient()

    def test_swagger_schema_and_docs_are_public(self):
        self.assertEqual(self.client.get('/api/docs/').status_code, 200)
        response = self.client.get('/api/schema/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/vnd.oai.openapi; charset=utf-8')

    def test_report_route_rejects_anonymous_user(self):
        response = self.client.get('/api/reportes/')
        self.assertEqual(response.status_code, 401)

    def test_full_demo_creates_subject_quizzes_idempotently(self):
        with override_settings(DEBUG=True, DEMO_ACCOUNTS_ENABLED=True):
            call_command('setup_demo_accounts', stdout=StringIO())
            call_command('setup_full_demo', stdout=StringIO())
            call_command('setup_full_demo', stdout=StringIO())

        titles = set(Quiz.objects.values_list('title', flat=True))
        self.assertIn('Simulacro Saber TyT - Matemáticas', titles)
        self.assertIn('Simulacro Saber TyT - Español', titles)
        self.assertIn('Simulacro Saber TyT - Inglés', titles)
        self.assertIn('Simulacro Saber TyT - Naturales', titles)
        self.assertIn('Simulacro Saber TyT - Ciencias', titles)
        self.assertGreaterEqual(
            Question.objects.filter(category__name__in=[
                'Matemáticas', 'Español', 'Inglés', 'Naturales', 'Ciencias',
            ]).count(),
            20,
        )

    def test_mojibake_migration_repairs_question_and_option_text(self):
        self.question.stem = 'Â¿QuÃ© medida protege mejor los ecosistemas?'
        self.question.save(update_fields=['stem'])
        self.correct_option.text = 'Conservar hÃ¡bitats y regular los recursos.'
        self.correct_option.save(update_fields=['text'])

        migration = import_module(
            'evaluaciones.migrations.0009_repair_mojibake_in_academic_text'
        )
        self.assertEqual(
            migration.repair_text('Â¿QuÃ© medida protege mejor los ecosistemas?'),
            '¿Qué medida protege mejor los ecosistemas?',
        )
        migration.repair_question_data(apps, connection.schema_editor())

        self.question.refresh_from_db()
        self.correct_option.refresh_from_db()
        self.assertEqual(self.question.stem, '¿Qué medida protege mejor los ecosistemas?')
        self.assertEqual(self.correct_option.text, 'Conservar hábitats y regular los recursos.')

    def test_report_filters_accept_year_course_and_axis(self):
        login = self.client.post('/api/auth/token/', {
            'username': 'admin-demo',
            'password': 'Admin-demo-123!',
        }, format='json')
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")

        response = self.client.get('/api/reportes/', {
            'year': str(timezone.now().year),
            'course': 'Matemáticas',
            'axis': 'Razonamiento',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('filters', response.data)
        self.assertIn('results', response.data)

    def test_report_filters_aggregate_results_and_export_complete_xlsx(self):
        self.assertIn('results.view_all', self.admin_role.permissions)
        self.quiz.academic_period = '2026-2'
        self.quiz.course_group = 'Sexto A'
        self.quiz.save(update_fields=['academic_period', 'course_group'])
        attempt = Attempt.objects.create(
            user=self.student,
            quiz=self.quiz,
            status=Attempt.Status.COMPLETED,
            grade=Decimal('5.00'),
            submitted_at=timezone.now(),
        )
        from .models import AttemptAnswer
        AttemptAnswer.objects.create(
            attempt=attempt,
            question=self.question,
            selected_option=self.correct_option,
        )
        self.client.force_authenticate(self.admin)

        response = self.client.get('/api/reportes/', {
            'year': timezone.now().year,
            'period': '2026-2',
            'course': 'Sexto A',
            'axis': 'Razonamiento cuantitativo',
            'student': self.student.username,
            'page_size': 10,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['summary']['students_evaluated'], 1)
        self.assertEqual(response.data['summary']['completed_attempts'], 1)
        self.assertEqual(response.data['summary']['passed'], 1)
        self.assertEqual(response.data['axes'][0]['correct'], 1)
        self.assertEqual(response.data['facets']['periods'], ['2026-2'])
        self.assertEqual(response.data['facets']['courses'], ['Sexto A'])
        self.assertEqual([row['id'] for row in response.data['results']], [attempt.pk])

        export = self.client.get('/api/reportes/export/consolidated/', {
            'period': '2026-2',
            'course': 'Sexto A',
        })
        self.assertEqual(export.status_code, 200)
        workbook = load_workbook(BytesIO(export.content), read_only=True)
        self.assertIn('Consolidado general', workbook.sheetnames)
        self.assertIn('Preguntas difíciles', workbook.sheetnames)
        self.assertEqual(workbook['Consolidado general']['A5'].value, timezone.now().year)
        for report_type in ['axes', 'history']:
            export = self.client.get(f'/api/reportes/export/{report_type}/', {'student': 'sin-resultados'})
            self.assertEqual(export.status_code, 200)
            self.assertEqual(load_workbook(BytesIO(export.content), read_only=True).active.max_row, 4)
        history = self.client.get('/api/reportes/export/history/', {'student': self.student.username})
        history_workbook = load_workbook(BytesIO(history.content), read_only=True)
        self.assertIn('Detalle de respuestas', history_workbook.sheetnames)
        answer_sheet = history_workbook['Detalle de respuestas']
        self.assertEqual(answer_sheet['E2'].value, 'A. 4')
        self.assertEqual(answer_sheet['F2'].value, 'A. 4')
        self.assertEqual(answer_sheet['G2'].value, 'Correcta')

    def test_report_export_requires_authentication_and_rejects_bad_type(self):
        self.assertEqual(self.client.get('/api/reportes/export/history/').status_code, 401)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get('/api/reportes/export/unknown/').status_code, 404)

    def test_jwt_login_refresh_and_logout(self):
        response = self.client.post('/api/auth/token/', {'username': 'student-demo', 'password': 'Student-demo-123!'}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIn('access', response.data)
        self.assertIn('refresh', response.data)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        self.assertEqual(self.client.get('/api/auth/me/').data['role_slug'], 'estudiante')

        refresh = response.data['refresh']
        refresh_response = self.client.post('/api/auth/token/refresh/', {'refresh': refresh}, format='json')
        self.assertEqual(refresh_response.status_code, 200)
        logout = self.client.post('/api/auth/logout/', {'refresh': refresh_response.data['refresh']}, format='json')
        self.assertEqual(logout.status_code, 205)
        invalid_refresh = self.client.post('/api/auth/token/refresh/', {'refresh': refresh_response.data['refresh']}, format='json')
        self.assertEqual(invalid_refresh.status_code, 401)

    def test_disabled_account_cannot_login(self):
        self.student.is_active = False
        self.student.save(update_fields=['is_active'])
        response = self.client.post('/api/auth/token/', {'username': 'student-demo', 'password': 'Student-demo-123!'}, format='json')
        self.assertEqual(response.status_code, 401)

    def test_login_error_is_localized(self):
        response = self.client.post('/api/auth/token/', {
            'username': 'not-found@sabertyt.edu.co',
            'password': 'incorrecta',
        }, format='json')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.data['detail'], 'No se encontró una cuenta activa con esas credenciales.')

    def test_login_accepts_email_and_username(self):
        self.student.email = 'student@putumayo.edu.co'
        self.student.save(update_fields=['email'])
        response = self.client.post('/api/auth/token/', {
            'username': 'STUDENT@PUTUMAYO.EDU.CO',
            'password': 'Student-demo-123!',
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIn('access', response.data)

    @override_settings(DEBUG=True, DEMO_ACCOUNTS_ENABLED=True)
    def test_demo_setup_creates_accounts_idempotently_and_authenticates(self):
        output = StringIO()
        call_command('setup_demo_accounts', stdout=output)
        call_command('setup_demo_accounts', stdout=StringIO())

        for email, role_slug in [
            ('admin@sabertyt.edu.co', 'administrador'),
            ('docente@sabertyt.edu.co', 'docente'),
            ('estudiante@sabertyt.edu.co', 'estudiante'),
        ]:
            user = User.objects.get(email=email)
            self.assertTrue(user.check_password('demostracion'))
            self.assertEqual(user.profile.role.slug, role_slug)
            self.assertTrue(user.is_active)

        for email, role_slug in [
            ('admin@sabertyt.edu.co', 'administrador'),
            ('docente@sabertyt.edu.co', 'docente'),
            ('estudiante@sabertyt.edu.co', 'estudiante'),
        ]:
            login = self.client.post('/api/auth/token/', {
                'username': email,
                'password': 'demostracion',
            }, format='json')
            self.assertEqual(login.status_code, 200)
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")
            self.assertEqual(self.client.get('/api/auth/me/').data['role_slug'], role_slug)
        self.assertTrue(self.client.get('/api/auth/demo-accounts/').data['enabled'])
        self.student_role.is_active = False
        self.student_role.save(update_fields=['is_active'])
        self.assertFalse(self.client.get('/api/auth/demo-accounts/').data['enabled'])

    @override_settings(DEBUG=True, DEMO_ACCOUNTS_ENABLED=True)
    def test_demo_setup_does_not_overwrite_an_existing_account(self):
        existing = User.objects.create_user(
            'admin@sabertyt.edu.co',
            email='admin@sabertyt.edu.co',
            password='User-selected-password-123!',
        )
        with self.assertRaises(CommandError):
            call_command('setup_demo_accounts', stdout=StringIO())
        existing.refresh_from_db()
        self.assertTrue(existing.check_password('User-selected-password-123!'))
        self.assertFalse(User.objects.filter(email='docente@sabertyt.edu.co').exists())

    @override_settings(DEBUG=True, DEMO_ACCOUNTS_ENABLED=True)
    def test_demo_evaluation_setup_is_idempotent_and_creates_available_quiz(self):
        call_command('setup_demo_accounts', stdout=StringIO())
        science_category = Category.objects.create(name='Ciencias')
        legacy_question = Question.objects.create(
            category=science_category,
            stem='La Tierra gira alrededor del Sol.',
            competency='',
        )
        call_command('setup_demo_evaluation', stdout=StringIO())
        call_command('setup_demo_evaluation', stdout=StringIO())

        quiz = Quiz.objects.get(title='Simulacro de demostración Saber TyT - Matemáticas y Español')
        questions = list(quiz.questions.select_related('category'))
        legacy_question.refresh_from_db()
        self.assertTrue(quiz.is_available())
        self.assertEqual(len(questions), 6)
        self.assertEqual({question.category.name for question in questions}, {'Matemáticas', 'Español'})
        self.assertTrue(all(question.competency for question in questions))
        self.assertTrue(all(question.options.filter(is_correct=True).count() == 1 for question in questions))
        self.assertEqual(legacy_question.competency, 'Explicación de fenómenos')
        self.assertEqual(Quiz.objects.filter(title=quiz.title).count(), 1)

    @override_settings(DEBUG=False, DEMO_ACCOUNTS_ENABLED=True)
    def test_demo_accounts_are_not_published_or_created_outside_debug(self):
        response = self.client.get('/api/auth/demo-accounts/')
        self.assertEqual(response.data, {'enabled': False})
        with self.assertRaises(CommandError):
            call_command('setup_demo_accounts', stdout=StringIO())

    def test_login_role_options_only_expose_active_role_names_and_slugs(self):
        Role.objects.create(name='Docente personalizado', slug='docente-personalizado', permissions=['questions.manage'])
        Role.objects.create(name='Desactivado', slug='desactivado', is_active=False)
        response = self.client.get('/api/auth/roles/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {'name': 'Administrador', 'slug': 'administrador'},
                {'name': 'Docente', 'slug': 'docente'},
                {'name': 'Docente personalizado', 'slug': 'docente-personalizado'},
                {'name': 'Estudiante', 'slug': 'estudiante'},
            ],
        )
        self.assertNotIn('permissions', str(response.data))

    def test_home_page_is_served_by_django(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Simulador Saber TyT')
        self.assertContains(response, 'evaluaciones/app.css')
        self.assertContains(response, 'evaluaciones/app.js')

    def test_database_health_reports_live_database(self):
        response = self.client.get('/api/health/')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['connected'])
        self.assertIn(response.data['engine'], ['mysql', 'sqlite'])

    def test_role_permissions_are_checked_by_server(self):
        self.client.force_authenticate(self.student)
        denied = self.client.get('/api/questions/')
        self.assertEqual(denied.status_code, 403)
        self.client.force_authenticate(self.admin)
        allowed = self.client.get('/api/questions/')
        self.assertEqual(allowed.status_code, 200)

    def test_custom_role_allows_only_assigned_permissions(self):
        teacher_role = Role.objects.create(
            name='Docente Evaluador',
            slug='docente-evaluador',
            permissions=['questions.manage'],
        )
        teacher = User.objects.create_user('teacher-demo', password='Teacher-demo-123!')
        UserProfile.objects.create(user=teacher, role=teacher_role)
        self.client.force_authenticate(teacher)
        self.assertEqual(self.client.get('/api/questions/').status_code, 200)
        self.assertEqual(self.client.get('/api/users/').status_code, 403)
        self.assertEqual(self.client.get('/api/quizzes/').status_code, 403)
        teacher_role.is_active = False
        teacher_role.save(update_fields=['is_active'])
        self.assertEqual(self.client.get('/api/questions/').status_code, 403)

    def test_django_admin_respects_custom_role_permissions(self):
        teacher_role = Role.objects.create(
            name='Docente de preguntas',
            slug='docente-preguntas',
            permissions=['questions.manage'],
        )
        self.client.force_authenticate(self.admin)
        created = self.client.post('/api/users/', {
            'username': 'admin-teacher',
            'password': 'Admin-teacher-345!',
            'role_id': teacher_role.pk,
            'is_active': True,
        }, format='json')
        self.assertEqual(created.status_code, 201)
        self.client.force_authenticate(user=None)
        self.assertTrue(self.client.login(username='admin-teacher', password='Admin-teacher-345!'))
        self.assertEqual(self.client.get('/admin/evaluaciones/question/').status_code, 200)
        self.assertEqual(self.client.get('/admin/auth/user/').status_code, 403)
        teacher_role.is_active = False
        teacher_role.save(update_fields=['is_active'])
        self.assertEqual(self.client.get('/admin/').status_code, 403)

    def test_admin_role_form_displays_configurable_permissions(self):
        superuser = User.objects.create_superuser('root-demo', password='Root-demo-123!')
        self.assertTrue(self.client.login(username=superuser.username, password='Root-demo-123!'))
        response = self.client.get(f'/admin/evaluaciones/role/{self.student_role.pk}/change/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'questions.manage')
        self.assertContains(response, 'results.view_own')

    def test_student_can_start_answer_and_get_grade_without_correct_answer_leak(self):
        self.client.force_authenticate(self.student)
        available = self.client.get('/api/quizzes/available/')
        self.assertEqual(available.status_code, 200)
        self.assertEqual(len(available.data), 1)

        start = self.client.post(f'/api/quizzes/{self.quiz.pk}/attempts/', {}, format='json')
        self.assertEqual(start.status_code, 201)
        self.assertEqual(start.data['duration_minutes'], self.quiz.duration_minutes)
        self.assertEqual(start.data['attempt_number'], 1)
        self.assertEqual(start.data['attempts_allowed'], self.quiz.attempts_allowed)
        self.assertEqual(start.data['student_name'], self.student.username)
        payload = str(start.data)
        self.assertNotIn('is_correct', payload)
        self.assertNotIn('isCorrect', payload)
        question = start.data['questions'][0]
        answer = self.client.post(
            f"/api/attempts/{start.data['id']}/answers/",
            {'question_id': question['id'], 'option_id': self.correct_option.id},
            format='json',
        )
        self.assertEqual(answer.status_code, 200)
        resumed = self.client.get(f"/api/attempts/{start.data['id']}/")
        self.assertEqual(resumed.data['saved_answers'], {str(question['id']): self.correct_option.id})
        self.assertNotIn('is_correct', str(resumed.data))
        submitted = self.client.post(f"/api/attempts/{start.data['id']}/submit/", {}, format='json')
        self.assertEqual(submitted.status_code, 200)
        self.assertEqual(Decimal(submitted.data['grade']), Decimal('5.00'))
        self.assertEqual(submitted.data['status'], Attempt.Status.COMPLETED)
        self.assertEqual(submitted.data['questions'], [])
        student_detail = self.client.get(f"/api/attempts/{start.data['id']}/")
        self.assertNotIn('answer_review', student_detail.data)

    def test_student_report_only_returns_grade_and_attempt_count_without_axes(self):
        first_attempt = Attempt.objects.create(
            user=self.student,
            quiz=self.quiz,
            status=Attempt.Status.COMPLETED,
            grade=Decimal('4.00'),
            submitted_at=timezone.now(),
        )
        second_attempt = Attempt.objects.create(
            user=self.student,
            quiz=self.quiz,
            status=Attempt.Status.COMPLETED,
            grade=Decimal('5.00'),
            submitted_at=timezone.now(),
        )
        self.client.force_authenticate(self.student)

        report = self.client.get('/api/reportes/')

        self.assertEqual(report.status_code, 200)
        self.assertNotIn('axes', report.data)
        self.assertNotIn('difficulty', report.data)
        self.assertNotIn('facets', report.data)
        self.assertNotIn('summary', report.data)
        self.assertEqual([row['id'] for row in report.data['results']], [second_attempt.pk, first_attempt.pk])
        self.assertEqual([row['attempt_number'] for row in report.data['results']], [2, 1])
        self.assertTrue(all(row['attempts_allowed'] == 2 for row in report.data['results']))
        self.assertEqual(
            {key for key in report.data['results'][0]},
            {
                'id', 'quiz', 'quiz_title', 'attempt_number', 'attempts_allowed',
                'started_at', 'submitted_at', 'status', 'grade', 'max_grade',
                'answer_review_available',
            },
        )
        self.assertTrue(all(row['answer_review_available'] for row in report.data['results']))
        self.assertEqual(self.client.get('/api/reportes/?axis=Razonamiento').status_code, 403)
        self.assertEqual(self.client.get('/api/reportes/export/axes/').status_code, 403)

    def test_student_answer_review_unlocks_only_after_all_attempts_are_completed(self):
        first_attempt = Attempt.objects.create(
            user=self.student,
            quiz=self.quiz,
            status=Attempt.Status.COMPLETED,
            grade=Decimal('0.00'),
            submitted_at=timezone.now(),
        )
        wrong_option = self.question.options.get(letter='B')
        from .models import AttemptAnswer
        AttemptAnswer.objects.create(
            attempt=first_attempt,
            question=self.question,
            selected_option=wrong_option,
        )
        self.client.force_authenticate(self.student)

        locked = self.client.get(f'/api/attempts/{first_attempt.pk}/')
        self.assertEqual(locked.status_code, 403)
        report_before_final_attempt = self.client.get('/api/reportes/')
        self.assertFalse(report_before_final_attempt.data['results'][0]['answer_review_available'])

        final_attempt = Attempt.objects.create(user=self.student, quiz=self.quiz)
        still_locked = self.client.get(f'/api/attempts/{first_attempt.pk}/')
        self.assertEqual(still_locked.status_code, 403)

        final_attempt.status = Attempt.Status.COMPLETED
        final_attempt.grade = Decimal('3.00')
        final_attempt.submitted_at = timezone.now()
        final_attempt.save(update_fields=['status', 'grade', 'submitted_at'])

        unlocked = self.client.get(f'/api/attempts/{first_attempt.pk}/')
        self.assertEqual(unlocked.status_code, 200)
        self.assertEqual(unlocked.data['answer_review'][0]['selected_letter'], 'B')
        self.assertFalse(unlocked.data['answer_review'][0]['is_correct'])
        self.assertEqual(self.client.get(f'/api/attempts/{final_attempt.pk}/').status_code, 200)
        report_after_final_attempt = self.client.get('/api/reportes/')
        self.assertTrue(all(row['answer_review_available'] for row in report_after_final_attempt.data['results']))

    def test_student_can_review_answers_after_submitting_last_allowed_attempt(self):
        wrong_option = self.question.options.get(letter='B')
        self.client.force_authenticate(self.student)
        attempt_ids = []
        grades = []

        for option in (wrong_option, self.correct_option):
            start = self.client.post(f'/api/quizzes/{self.quiz.pk}/attempts/', {}, format='json')
            self.assertEqual(start.status_code, 201, start.data)
            attempt_ids.append(start.data['id'])
            question = start.data['questions'][0]
            answer = self.client.post(
                f"/api/attempts/{start.data['id']}/answers/",
                {'question_id': question['id'], 'option_id': option.id},
                format='json',
            )
            self.assertEqual(answer.status_code, 200, answer.data)
            submitted = self.client.post(f"/api/attempts/{start.data['id']}/submit/", {}, format='json')
            self.assertEqual(submitted.status_code, 200, submitted.data)
            grades.append(Decimal(submitted.data['grade']))
            if len(attempt_ids) == 1:
                self.assertEqual(
                    self.client.get(f"/api/attempts/{attempt_ids[0]}/").status_code,
                    403,
                )

        self.assertEqual(grades, [Decimal('0.00'), Decimal('5.00')])
        report = self.client.get('/api/reportes/')
        self.assertTrue(all(row['answer_review_available'] for row in report.data['results']))
        for attempt_id, selected_letter, expected_correct in (
            (attempt_ids[0], 'B', False),
            (attempt_ids[1], 'A', True),
        ):
            detail = self.client.get(f'/api/attempts/{attempt_id}/')
            self.assertEqual(detail.status_code, 200, detail.data)
            self.assertEqual(detail.data['answer_review'][0]['selected_letter'], selected_letter)
            self.assertEqual(detail.data['answer_review'][0]['is_correct'], expected_correct)

    def test_completed_attempts_unlock_review_even_if_an_extra_attempt_is_in_progress(self):
        self.quiz.attempts_allowed = 2
        self.quiz.save(update_fields=['attempts_allowed'])
        completed_attempts = [
            Attempt.objects.create(
                user=self.student,
                quiz=self.quiz,
                status=Attempt.Status.COMPLETED,
                grade=Decimal(grade),
                submitted_at=timezone.now(),
            )
            for grade in ('2.00', '5.00')
        ]
        Attempt.objects.create(user=self.student, quiz=self.quiz, status=Attempt.Status.IN_PROGRESS)
        self.client.force_authenticate(self.student)

        detail = self.client.get(f'/api/attempts/{completed_attempts[0].pk}/')
        report = self.client.get('/api/reportes/')

        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertIn('answer_review', detail.data)
        self.assertTrue(all(row['answer_review_available'] for row in report.data['results']))

    def test_teacher_report_groups_attempts_per_student_and_shows_highest_grade(self):
        self.quiz.attempts_allowed = 3
        self.quiz.save(update_fields=['attempts_allowed'])
        first_started_at = timezone.now() - timedelta(hours=3)
        student_attempts = [
            Attempt.objects.create(
                user=self.student,
                quiz=self.quiz,
                status=Attempt.Status.COMPLETED,
                grade=grade,
                started_at=first_started_at + timedelta(hours=index),
                submitted_at=first_started_at + timedelta(hours=index, minutes=20),
            )
            for index, grade in enumerate((
                Decimal('2.50'),
                Decimal('4.75'),
                Decimal('3.50'),
            ))
        ]
        Attempt.objects.create(
            user=self.other_student,
            quiz=self.quiz,
            status=Attempt.Status.COMPLETED,
            grade=Decimal('3.00'),
            submitted_at=timezone.now(),
        )
        self.client.force_authenticate(self.admin)

        report = self.client.get('/api/reportes/')

        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.data['student_group_count'], 2)
        student_group = next(
            group for group in report.data['student_groups']
            if group['student_username'] == self.student.username
        )
        self.assertEqual(student_group['attempt_count'], 3)
        self.assertEqual(student_group['attempts_allowed'], 3)
        self.assertEqual(Decimal(student_group['highest_grade']), Decimal('4.75'))
        self.assertEqual(
            [attempt['id'] for attempt in student_group['attempts']],
            [attempt.pk for attempt in student_attempts],
        )

    def test_admin_can_review_selected_and_correct_answers_for_completed_attempt(self):
        attempt = Attempt.objects.create(
            user=self.student,
            quiz=self.quiz,
            status=Attempt.Status.COMPLETED,
            grade=Decimal('0.00'),
            submitted_at=timezone.now(),
        )
        wrong_option = self.question.options.get(letter='B')
        from .models import AttemptAnswer
        AttemptAnswer.objects.create(
            attempt=attempt,
            question=self.question,
            selected_option=wrong_option,
        )

        self.client.force_authenticate(self.admin)
        response = self.client.get(f'/api/attempts/{attempt.pk}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['answer_review'], [{
            'question_id': self.question.pk,
            'question': self.question.stem,
            'category': self.category.name,
            'selected_letter': 'B',
            'selected_text': '5',
            'correct_letter': 'A',
            'correct_text': '4',
            'is_correct': False,
            'feedback': '',
        }])

        teacher_role = Role.objects.create(
            name='Docente revisor',
            slug='docente-revisor-intentos',
            permissions=['results.view_assigned'],
        )
        teacher = User.objects.create_user('teacher-reviewer', password='Teacher-reviewer-123!')
        UserProfile.objects.create(user=teacher, role=teacher_role)
        self.quiz.created_by = teacher
        self.quiz.save(update_fields=['created_by'])

        self.client.force_authenticate(teacher)
        teacher_detail = self.client.get(f'/api/attempts/{attempt.pk}/')

        self.assertEqual(teacher_detail.status_code, 200)
        self.assertEqual(teacher_detail.data['answer_review'][0]['selected_letter'], 'B')
        self.assertFalse(teacher_detail.data['answer_review'][0]['is_correct'])

    def test_student_cannot_read_another_users_attempt(self):
        attempt = Attempt.objects.create(user=self.student, quiz=self.quiz)
        self.client.force_authenticate(self.other_student)
        response = self.client.get(f'/api/attempts/{attempt.pk}/')
        self.assertEqual(response.status_code, 403)

    def test_student_cannot_start_outside_availability_or_over_attempt_limit(self):
        self.client.force_authenticate(self.student)
        self.quiz.opens_at = timezone.now() + timedelta(days=1)
        self.quiz.save(update_fields=['opens_at'])
        response = self.client.post(f'/api/quizzes/{self.quiz.pk}/attempts/', {}, format='json')
        self.assertEqual(response.status_code, 400)
        self.quiz.opens_at = timezone.now() - timedelta(hours=1)
        self.quiz.attempts_allowed = 1
        self.quiz.save(update_fields=['opens_at', 'attempts_allowed'])
        Attempt.objects.create(user=self.student, quiz=self.quiz)
        response = self.client.post(f'/api/quizzes/{self.quiz.pk}/attempts/', {}, format='json')
        self.assertEqual(response.status_code, 400)
        available = self.client.get('/api/quizzes/available/')
        self.assertEqual(len(available.data), 1)
        self.assertEqual(available.data[0]['attempts_remaining'], 0)
        self.assertFalse(available.data[0]['can_start'])

    def test_student_sees_published_quizzes_before_opening_and_after_closing(self):
        future_quiz = Quiz.objects.create(
            title='Evaluación programada',
            opens_at=timezone.now() + timedelta(days=1),
            closes_at=timezone.now() + timedelta(days=2),
            duration_minutes=30,
            is_active=True,
        )
        future_quiz.questions.add(self.question)
        closed_quiz = Quiz.objects.create(
            title='Evaluación cerrada',
            opens_at=timezone.now() - timedelta(days=2),
            closes_at=timezone.now() - timedelta(days=1),
            duration_minutes=30,
            is_active=True,
        )
        closed_quiz.questions.add(self.question)

        self.client.force_authenticate(self.student)
        response = self.client.get('/api/quizzes/available/')

        self.assertEqual(response.status_code, 200)
        quizzes = {quiz['title']: quiz for quiz in response.data}
        self.assertIn('Evaluación programada', quizzes)
        self.assertFalse(quizzes['Evaluación programada']['can_start'])
        self.assertIn('Evaluación cerrada', quizzes)
        self.assertFalse(quizzes['Evaluación cerrada']['can_start'])

    def test_student_cannot_save_answers_after_attempt_deadline(self):
        attempt = Attempt.objects.create(user=self.student, quiz=self.quiz)
        Attempt.objects.filter(pk=attempt.pk).update(
            started_at=timezone.now() - timedelta(minutes=self.quiz.duration_minutes + 1),
        )
        self.client.force_authenticate(self.student)
        response = self.client.post(
            f'/api/attempts/{attempt.pk}/answers/',
            {'question_id': self.question.pk, 'option_id': self.correct_option.pk},
            format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(attempt.answers.exists())

    def test_question_cannot_be_deactivated_during_an_active_attempt(self):
        Attempt.objects.create(user=self.student, quiz=self.quiz)
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            f'/api/questions/{self.question.pk}/',
            {'is_active': False},
            format='json',
        )
        self.assertEqual(response.status_code, 400)

    def test_admin_can_create_user_with_role(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post('/api/users/', {
            'username': 'new-student',
            'password': 'New-student-345!',
            'role_id': self.student_role.pk,
            'is_active': True,
        }, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['role'], 'Estudiante')

    def test_user_can_update_profile_and_change_password(self):
        self.client.force_authenticate(self.student)
        profile = self.client.patch('/api/auth/me/', {
            'first_name': 'Ana',
            'email': 'ana@putumayo.edu.co',
            'institutional_code': 'EST-2026-01',
        }, format='json')
        self.assertEqual(profile.status_code, 200)
        self.assertEqual(profile.data['first_name'], 'Ana')
        self.assertEqual(profile.data['institutional_code'], 'EST-2026-01')

        changed = self.client.post('/api/auth/password/', {
            'current_password': 'Student-demo-123!',
            'new_password': 'V@lid-NewPass-8201!',
        }, format='json')
        self.assertEqual(changed.status_code, 200)
        self.student.refresh_from_db()
        self.assertTrue(self.student.check_password('V@lid-NewPass-8201!'))

    def test_admin_can_read_and_update_system_settings(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch('/api/settings/', {
            'institution_name': 'Institución de prueba',
            'support_email': 'soporte@putumayo.edu.co',
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['institution_name'], 'Institución de prueba')
        self.assertEqual(self.client.get('/api/settings/').data['support_email'], 'soporte@putumayo.edu.co')

        self.client.force_authenticate(self.student)
        denied = self.client.get('/api/settings/')
        self.assertEqual(denied.status_code, 403)

    def test_assigned_results_role_only_sees_attempts_for_its_quizzes(self):
        assigned_role = Role.objects.create(
            name='Docente Evaluador',
            slug='docente-evaluador-resultados',
            permissions=['quizzes.manage', 'results.view_assigned'],
        )
        teacher = User.objects.create_user('teacher-assigned', password='Teacher-demo-123!')
        UserProfile.objects.create(user=teacher, role=assigned_role)
        other_teacher = User.objects.create_user('teacher-other', password='Teacher-demo-123!')
        other_quiz = Quiz.objects.create(
            title='Cuestionario de otro docente',
            opens_at=timezone.now() - timedelta(minutes=5),
            closes_at=timezone.now() + timedelta(hours=1),
            duration_minutes=30,
            created_by=other_teacher,
        )
        self.quiz.created_by = teacher
        self.quiz.save(update_fields=['created_by'])
        own_attempt = Attempt.objects.create(user=self.student, quiz=self.quiz)
        Attempt.objects.create(user=self.other_student, quiz=other_quiz)

        self.client.force_authenticate(teacher)
        results = self.client.get('/api/attempts/')
        self.assertEqual(results.status_code, 200)
        self.assertEqual([row['id'] for row in results.data], [own_attempt.pk])
        self.assertEqual(self.client.get(f'/api/attempts/{own_attempt.pk}/').status_code, 200)
        other_attempt = Attempt.objects.get(quiz=other_quiz)
        self.assertEqual(self.client.get(f'/api/attempts/{other_attempt.pk}/').status_code, 403)

    def test_quiz_created_by_custom_role_is_scoped_to_its_owner(self):
        teacher_role = Role.objects.create(
            name='Docente de cuestionarios',
            slug='docente-cuestionarios',
            permissions=['quizzes.manage'],
        )
        teacher = User.objects.create_user('teacher-quizzes', password='Teacher-demo-123!')
        UserProfile.objects.create(user=teacher, role=teacher_role)
        self.client.force_authenticate(teacher)
        created = self.client.post('/api/quizzes/', {
            'title': 'Evaluación del docente',
            'description': 'Evaluación de práctica',
            'question_ids': [self.question.pk],
            'opens_at': (timezone.now() - timedelta(minutes=5)).isoformat(),
            'closes_at': (timezone.now() + timedelta(hours=1)).isoformat(),
            'duration_minutes': 25,
            'attempts_allowed': 2,
            'max_grade': '5.00',
            'passing_grade': '3.50',
            'is_active': True,
        }, format='json')
        self.assertEqual(created.status_code, 201)
        self.assertEqual(Quiz.objects.get(pk=created.data['id']).created_by, teacher)
        listed = self.client.get('/api/quizzes/')
        self.assertEqual([quiz['id'] for quiz in listed.data], [created.data['id']])
        self.client.force_authenticate(self.student)
        available = self.client.get('/api/quizzes/available/')
        self.assertIn(created.data['id'], [quiz['id'] for quiz in available.data])

    def test_quiz_maximum_grade_is_fixed_to_five(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post('/api/quizzes/', {
            'title': 'Nota fuera de escala',
            'question_ids': [self.question.pk],
            'opens_at': (timezone.now() - timedelta(minutes=5)).isoformat(),
            'closes_at': (timezone.now() + timedelta(hours=1)).isoformat(),
            'duration_minutes': 25,
            'attempts_allowed': 1,
            'max_grade': '4.50',
            'passing_grade': '3.00',
            'is_active': True,
        }, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertIn('max_grade', response.data)

    def test_question_api_rejects_duplicate_in_same_category(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post('/api/questions/', {
            'category': self.category.pk,
            'competency': 'Razonamiento cuantitativo',
            'type': 'MULTIPLE',
            'stem': f'  {self.question.stem.upper()}  ',
            'default_score': '1.00',
            'options': [
                {'letter': 'A', 'text': 'Opción A', 'is_correct': True},
                {'letter': 'B', 'text': 'Opción B', 'is_correct': False},
            ],
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('stem', response.data)

    def test_question_api_requires_competency_and_supports_edit_and_deactivation(self):
        self.client.force_authenticate(self.admin)
        payload = {
            'category': self.category.pk,
            'competency': 'Interpretación y representación',
            'type': 'MULTIPLE',
            'stem': '¿Cuál opción representa el resultado?',
            'default_score': '2.50',
            'options': [
                {'letter': 'A', 'text': 'Primera opción', 'is_correct': False},
                {'letter': 'B', 'text': 'Segunda opción', 'is_correct': True},
            ],
        }
        created = self.client.post('/api/questions/', payload, format='json')
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.data['competency'], 'Interpretación y representación')

        missing_competency = {**payload, 'stem': 'Pregunta sin competencia', 'competency': ''}
        invalid = self.client.post('/api/questions/', missing_competency, format='json')
        self.assertEqual(invalid.status_code, 400)
        self.assertIn('competency', invalid.data)

        multiple_correct = {**payload, 'stem': 'Pregunta con dos respuestas correctas'}
        multiple_correct['options'] = [
            {'letter': 'A', 'text': 'Primera opción', 'is_correct': True},
            {'letter': 'B', 'text': 'Segunda opción', 'is_correct': True},
        ]
        invalid_options = self.client.post('/api/questions/', multiple_correct, format='json')
        self.assertEqual(invalid_options.status_code, 400)
        self.assertIn('exactamente una respuesta correcta', str(invalid_options.data))

        question_id = created.data['id']
        edited = self.client.patch(f'/api/questions/{question_id}/', {
            'stem': '¿Cuál opción muestra el resultado?',
        }, format='json')
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.data['stem'], '¿Cuál opción muestra el resultado?')

        deactivated = self.client.patch(f'/api/questions/{question_id}/', {'is_active': False}, format='json')
        self.assertEqual(deactivated.status_code, 200)
        self.assertFalse(deactivated.data['is_active'])

    def test_import_validator_rejects_duplicates_and_invalid_options(self):
        rows = [
            {'rowNumber': 2, 'values': {'categoria': 'Ciencias', 'competencia': 'Ciencias naturales', 'tipo': 'MULTIPLE', 'enunciado': 'Pregunta', 'puntaje_defecto': 1, 'opcion_a': 'A', 'opcion_b': 'B', 'correcta': 'A'}},
            {'rowNumber': 3, 'values': {'categoria': 'Ciencias', 'competencia': 'Ciencias naturales', 'tipo': 'MULTIPLE', 'enunciado': 'Pregunta', 'puntaje_defecto': 1, 'opcion_a': 'A', 'opcion_b': 'B', 'correcta': 'A'}},
            {'rowNumber': 4, 'values': {'categoria': 'Ciencias', 'competencia': 'Ciencias naturales', 'tipo': 'MULTIPLE', 'enunciado': 'Sin opción', 'puntaje_defecto': 1, 'opcion_a': 'A', 'opcion_b': '', 'correcta': 'B'}},
        ]
        valid, errors = validate_import_rows(rows)
        self.assertEqual(len(valid), 1)
        self.assertEqual(len(errors), 2)
        self.assertIn('Ya existe una pregunta con la misma categoría y enunciado.', errors[0]['errors'])

    def test_import_validator_requires_competency_and_score(self):
        rows = [{
            'rowNumber': 2,
            'values': {
                'categoria': 'Matemáticas',
                'competencia': '',
                'tipo': 'MULTIPLE',
                'enunciado': 'Pregunta de prueba',
                'puntaje_defecto': '',
                'opcion_a': 'Opción A',
                'opcion_b': 'Opción B',
                'correcta': 'A',
            },
        }]
        valid, errors = validate_import_rows(rows)
        self.assertEqual(valid, [])
        self.assertIn('La competencia es obligatoria.', errors[0]['errors'])
        self.assertIn('El puntaje es obligatorio.', errors[0]['errors'])

    def test_import_validator_rejects_invalid_score_and_correct_option(self):
        rows = [
            {
                'rowNumber': 2,
                'values': {
                    'categoria': 'Matemáticas',
                    'competencia': 'Razonamiento cuantitativo',
                    'tipo': 'MULTIPLE',
                    'enunciado': 'Puntaje no numérico',
                    'puntaje_defecto': 'mucho',
                    'opcion_a': 'A',
                    'opcion_b': 'B',
                    'correcta': 'A',
                },
            },
            {
                'rowNumber': 3,
                'values': {
                    'categoria': 'Español',
                    'competencia': 'Lectura crítica',
                    'tipo': 'MULTIPLE',
                    'enunciado': 'Respuesta sin opción',
                    'puntaje_defecto': '1',
                    'opcion_a': 'A',
                    'opcion_b': 'B',
                    'correcta': 'C',
                },
            },
        ]
        valid, errors = validate_import_rows(rows)
        self.assertEqual(valid, [])
        self.assertIn('El puntaje debe ser un número válido.', errors[0]['errors'])
        self.assertIn('La opción marcada como correcta no tiene texto.', errors[1]['errors'])

    def test_template_download_and_preview_validate_excel(self):
        self.client.force_authenticate(self.admin)
        template = self.client.get('/api/imports/template/')
        self.assertEqual(template.status_code, 200)
        self.assertIn('spreadsheetml', template['Content-Type'])
        downloaded_workbook = load_workbook(BytesIO(template.content))
        template_sheet = downloaded_workbook['Plantilla']
        self.assertEqual(list(template_sheet.values)[0], tuple([
            'categoria', 'competencia', 'tipo', 'texto_base', 'enunciado',
            'retroalimentacion', 'puntaje_defecto', 'opcion_a', 'opcion_b',
            'opcion_c', 'opcion_d', 'correcta',
        ]))
        self.assertEqual(template_sheet.freeze_panes, 'A2')
        self.assertGreaterEqual(template_sheet.column_dimensions['E'].width, 40)
        self.assertEqual(template_sheet['A1'].font.color.rgb, '00FFFFFF')
        self.assertEqual(len(template_sheet.data_validations.dataValidation), 2)
        instructions = '\n'.join(
            str(cell)
            for row in downloaded_workbook['Instrucciones'].iter_rows(values_only=True)
            for cell in row
            if cell is not None
        )
        self.assertIn('materia o asignatura', instructions.lower())
        self.assertIn('Matemáticas, Español', instructions)
        self.assertIn('fila 2 es solo un ejemplo', instructions.lower())

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['categoria', 'competencia', 'tipo', 'texto_base', 'enunciado', 'retroalimentacion', 'puntaje_defecto', 'opcion_a', 'opcion_b', 'opcion_c', 'opcion_d', 'correcta'])
        sheet.append(['Matemáticas', 'Razonamiento cuantitativo', 'MULTIPLE', '', 'Una pregunta de matemáticas', '', 1, 'Sí', 'No', '', '', 'A'])
        sheet.append(['Español', 'Lectura crítica', 'MULTIPLE', '', 'Una pregunta de español', '', 1, 'Opción A', 'Opción B', '', '', 'B'])
        buffer = BytesIO()
        workbook.save(buffer)
        upload = SimpleUploadedFile('preguntas.xlsx', buffer.getvalue())
        preview = self.client.post('/api/imports/preview/', {'file': upload}, format='multipart')
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.data['valid'], 2)
        self.assertEqual(len(preview.data['rows']), 2)
        commit = self.client.post('/api/imports/commit/', {
            'file_name': 'preguntas.xlsx',
            'rows': preview.data['rows'],
        }, format='json')
        self.assertEqual(commit.status_code, 201)
        self.assertEqual(commit.data['successful'], 2)
        math_category = Category.objects.get(name='Matemáticas')
        spanish_category = Category.objects.get(name='Español')
        self.assertEqual(
            set(Question.objects.filter(stem__in=['Una pregunta de matemáticas', 'Una pregunta de español']).values_list('category__name', flat=True)),
            {'Matemáticas', 'Español'},
        )
        self.assertTrue(Question.objects.filter(stem='Una pregunta de matemáticas', category=math_category, competency='Razonamiento cuantitativo').exists())
        self.assertTrue(Question.objects.filter(stem='Una pregunta de español', category=spanish_category, competency='Lectura crítica').exists())
        history = self.client.get('/api/imports/')
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.data[0]['file_name'], 'preguntas.xlsx')
        self.assertEqual(history.data[0]['imported_rows'], 2)

    def test_csv_import_preview_accepts_utf8_and_windows_1252(self):
        self.client.force_authenticate(self.admin)
        headers = [
            'categoria', 'competencia', 'tipo', 'texto_base', 'enunciado',
            'retroalimentacion', 'puntaje_defecto', 'opcion_a', 'opcion_b',
            'opcion_c', 'opcion_d', 'correcta',
        ]
        questions = [
            ('preguntas-utf8.csv', 'utf-8-sig', ';', '¿Qué práctica protege los ecosistemas?'),
            ('preguntas-windows.csv', 'cp1252', ',', '¿Qué práctica protege la biodiversidad?'),
        ]

        for file_name, encoding, delimiter, stem in questions:
            output = StringIO(newline='')
            writer = csv.writer(output, delimiter=delimiter)
            writer.writerow(headers)
            writer.writerow([
                'Ciencias', 'Explicación de fenómenos', 'MULTIPLE', '',
                stem, 'Protege hábitats y reduce residuos.', 1,
                'Conservar hábitats.', 'Aumentar residuos.', '', '', 'A',
            ])
            upload = SimpleUploadedFile(
                file_name,
                output.getvalue().encode(encoding),
                content_type='text/csv',
            )
            preview = self.client.post(
                '/api/imports/preview/',
                {'file': upload},
                format='multipart',
            )

            self.assertEqual(preview.status_code, 200, preview.data)
            self.assertEqual(preview.data['valid'], 1)
            self.assertEqual(preview.data['rows'][0]['values']['enunciado'], stem)

    def test_import_commit_does_not_save_invalid_rows(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post('/api/imports/commit/', {
            'file_name': 'invalid.xlsx',
            'rows': [{'rowNumber': 2, 'values': {'categoria': 'Ciencias', 'competencia': 'Ciencias naturales', 'tipo': 'MULTIPLE', 'enunciado': 'Inválida', 'puntaje_defecto': 1, 'opcion_a': 'A', 'correcta': 'A'}}],
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Question.objects.filter(stem='Inválida').exists())
        history = self.client.get('/api/imports/')
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.data[0]['file_name'], 'invalid.xlsx')
        self.assertEqual(history.data[0]['error_rows'], 1)

    def test_import_can_attach_new_questions_to_an_authorized_quiz(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post('/api/imports/commit/', {
            'file_name': 'quiz.xlsx',
            'quiz_id': self.quiz.pk,
            'rows': [{
                'rowNumber': 2,
                'values': {
                    'categoria': 'Inglés',
                    'competencia': 'Lectura',
                    'tipo': 'MULTIPLE',
                    'enunciado': 'Pregunta vinculada al cuestionario',
                    'puntaje_defecto': '1',
                    'opcion_a': 'A',
                    'opcion_b': 'B',
                    'correcta': 'A',
                },
            }],
        }, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertTrue(self.quiz.questions.filter(stem='Pregunta vinculada al cuestionario').exists())
        from .models import ImportRecord
        self.assertEqual(ImportRecord.objects.get(pk=response.data['id']).destination_quiz, self.quiz)
