# Technula EduFlow — Complete Feature Inventory & Coverage Matrix

## 1. Backend API Modules (`backend/api/` — 346 Paths / 399 Operations)
| Module | Endpoint Count | Key Responsibilities |
|---|---:|---|
| Fees (`fee_api.py`, `fee_csv_preview_api.py`, `fee_extensions_api.py`) | 42 | Fee structures, optional/student-specific plans, concessions, waivers, late fines, Cashier POS, CSV preview/import, Razorpay/PayU/UPI receipts & refunds |
| Admin (`admin.py`, `admin_stats_api.py`, `school_api.py`, `branding_api.py`) | 49 | Staff/faculty CRUD & CSV, teacher class/subject assignments, student bulk upload/promotion, school settings, branding, dashboard stats |
| Exams & Marks (`exam_api.py`, `marks_api.py`, `report_card_api.py`, `exam_sheets_api.py`) | 43 | Exam creation wizard, papers, marks matrix, draft/submit/approve/publish lifecycle, report cards, OCR sheet scanning |
| Academic Ops (`timetable_api.py`, `datesheet_api.py`, `attendance_api.py`, `homework_api.py`, `diary_api.py`, `leave_api.py`, `almanac_api.py`, `holiday_api.py`, `calendar_api.py`) | 67 | Timetables & substitutions, datesheets, daily/bulk attendance, homework & submissions, class diary, leaves, almanac, holidays |
| Parent & Auth (`auth_api.py`, `parent_api.py`, `parent_profile_api.py`, `parent_code_api.py`) | 52 | Email/password login, mobile OTP login, link codes, pending parent approvals, multi-child switching, guardian profile changes |
| Student Ops & Safety (`gate_pass_api.py`, `visitor_log_api.py`, `certificate_api.py`, `ptc_api.py`, `activity_api.py`, `gallery_api.py`) | 54 | Digital gate passes & security scanner, visitor logs, TC/bonafide certificates, PTC slot booking, activities, gallery |
| Communication & Support (`chat_api.py`, `announcement_api.py`, `notification_api.py`, `broadcast_api.py`, `ticket_api.py`, `birthday_api.py`, `realtime_api.py`) | 25 | 1:1 parent-teacher chat, notices, multi-channel notifications (In-App/Email/WhatsApp/FCM), broadcasts, tickets, WebSockets |
| AI Analytics & Risk (`analytics_api.py`, `risk_api.py`, `risk_prediction_api.py`, `insights.py`, `reports_api.py`) | 21 | Class/subject teacher AI analytics, student dossier AI progress, risk prediction & case management, PDF reports |
| Platform SaaS (`superadmin_api.py`, `subscription_api.py`) | 20 | Multi-tenant school onboarding, subscription plans, PayU SaaS billing |

## 2. Web Frontend (`frontend/src/components/`)
- **Admin / Principal (`admin/` — 33 components):** `AdminDashboard`, `StaffManager`, `FacultyWorkspace`, `AssignmentDrawer`, `BulkStudentModal`, `BulkStudentUpload`, `BulkFacultyUpload`, `BulkTeacherAssignmentModal`, `UnifiedBulkCsvCard`, `UnifiedStudentActions`, `FeeManager`, `FeeAssignmentsTab`, `FeeConcessionsTab`, `CsvPreviewModal`, `ExamsManagement`, `ExamCreationWizard`, `ExamSheetManager`, `DatesheetManager`, `TimetableManager`, `HolidayManager`, `CalendarManager`, `AlmanacManager`, `ActivityManager`, `GalleryManager`, `GatePassQueue`, `VisitorLogManager`, `LeaveManager`, `PTCManager`, `CertificatesManager`, `PendingProfileQueue`, `BrandingManager`, `NotificationBroadcastModal`, `FacultyProfileDrawer`.
- **Teacher (`teacher/` — 8 components):** `TeacherPWA` (Attendance, Marks, Results, Feedback, Diary, Insights, Messages), `TeacherAnalyticsDashboard`, `TeacherSchedule`, `TeacherHomework`, `TeacherDatesheet`, `TeacherActivities`, `TeacherGallery`, `TeacherGatePass`.
- **Shared / Analytics / Comm / Other:** `Navbar`, `LoginModal`, `ForceResetPasswordScreen`, `ReportCardModal`, `RiskCenter`, `NotificationDropdown`, `StudentProgressAnalytics`, `SmoothAreaChart`, `TrendLine`, `BarChart`, `DonutChart`, `CircularAttendanceGauge`, `AnnouncementsCenter`, `ChatDrawer`, `TicketsCenter`, `ParentPortal`, `StudentPortal`, `GateSecurityScanner`, `PlanSelector`, `SuperAdminDashboard`.

## 3. Parent Mobile App (`parent_app/src/` — 24 screens + 9 components)
- **Screens:** `SchoolSelectScreen`, `LoginScreen`, `HomeScreen`, `AttendanceScreen`, `HomeworkScreen`, `TimetableScreen`, `DatesheetScreen`, `ReportCardScreen`, `ProgressReportScreen`, `FeesScreen`, `ChatScreen`, `NoticesScreen`, `DiaryScreen`, `PTCScreen`, `LeaveScreen`, `GatePassScreen`, `TeachersScreen`, `ActivitiesScreen`, `GalleryScreen`, `AlmanacScreen`, `HolidaysScreen`, `CertificatesScreen`, `ProfileEditScreen`, `TicketsScreen`.
- **Components:** `SmoothAreaChart`, `StudentProgressSection`, `DetailedProgressModal`, `CircularAttendanceCard`, `HeadsUpBanner`, `LinkChildModal`, `NotificationCenterModal`, `PrivacyPolicyModal`, `FeatureUnavailableCard`.
