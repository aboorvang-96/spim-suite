from django.db import models
from django.conf import settings
from django.core.validators import FileExtensionValidator, RegexValidator
from accounts.date_utils import validate_not_future


class JobRole(models.Model):
    SALARY_TYPE = (
        ('monthly', 'Monthly Salary'),
        ('daily', 'Daily Wage'),
    )
    admin_id    = models.CharField(max_length=20, db_index=True, default='PENDING')
    name        = models.CharField(max_length=150)
    salary_type = models.CharField(max_length=20, choices=SALARY_TYPE, default='monthly')
    base_salary = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_at  = models.DateTimeField(auto_now_add=True)
    updated_at  = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        unique_together = (('admin_id', 'name'),)

    def __str__(self):
        return self.name


def employee_doc_upload_to(instance, filename):
    """Storage path for Employee ID/KYC documents: employees/docs/<employee_id>/<file>.

    Uses the (admin-unique) employee_id string because the pk does not exist
    yet when a brand-new employee's files are first written. The bucket has
    AWS_S3_FILE_OVERWRITE=False so same-named files never overwrite each other.
    """
    # NB: on EmployeeDocument, `instance.employee_id` is the FK's integer pk,
    # not the employee code string; read the code from the related Employee.
    code = ''
    try:
        code = (instance.employee.employee_id or '')
    except Exception:
        pass
    folder = str(code).strip().replace('/', '_') or 'unassigned'
    return f'employees/docs/{folder}/{filename}'


_aadhar_validator = RegexValidator(r'^\d{12}$', 'Aadhar number must be exactly 12 digits.')
_doc_ext_validator = FileExtensionValidator(['pdf', 'jpg', 'jpeg', 'png'])


class Employee(models.Model):
    STATUS = (
        ('active', 'Active'),
        ('inactive', 'Inactive'),
        ('on_leave', 'On Leave'),
    )
    name                = models.CharField(max_length=150)
    employee_id         = models.CharField(max_length=50, blank=True, default='')
    # Role-level salary configuration (Task 5). `level` is paired with
    # `job_role` to look up a SalaryStructure row that auto-fills the
    # monetary fields below at employee creation time.
    level               = models.CharField(max_length=20, blank=True, default='')
    # Direct-contact and org-grouping fields surfaced in the SPIM Lite profile
    # screen. Kept as plain text to avoid coupling to existing branches.Branch
    # tenant lookups; admins are free to type whatever branch name they use.
    mobile              = models.CharField(max_length=20, blank=True, default='')
    branch              = models.CharField(max_length=100, blank=True, default='')
    # Profile photo (stored via DEFAULT_FILE_STORAGE — a Railway Bucket in
    # production). The phone number is the existing `mobile` column.
    photo               = models.ImageField(upload_to='employees/photos/', blank=True, null=True)
    # "Additional Information" (wizard step 4). Everything is optional.
    address             = models.TextField(blank=True, null=True)
    parents_name        = models.CharField(max_length=150, blank=True, null=True)
    spouse_name         = models.CharField(max_length=150, blank=True, null=True)
    nominee_name        = models.CharField(max_length=150, blank=True, null=True)
    nominee_relation    = models.CharField(max_length=50, blank=True, null=True)
    aadhar_number       = models.CharField(max_length=12, blank=True, null=True, validators=[_aadhar_validator])
    pan_number          = models.CharField(max_length=10, blank=True, null=True)
    passport_number     = models.CharField(max_length=20, blank=True, null=True)
    BLOOD_GROUPS = [('A+', 'A+'), ('A-', 'A-'), ('B+', 'B+'), ('B-', 'B-'),
                    ('AB+', 'AB+'), ('AB-', 'AB-'), ('O+', 'O+'), ('O-', 'O-')]
    blood_group         = models.CharField(max_length=3, blank=True, null=True, choices=BLOOD_GROUPS)
    # DEPRECATED (Phase 2b): single-file document fields superseded by the
    # EmployeeDocument related model (multi-file). Kept, unused by the UI, so no
    # destructive migration is needed; a future phase can drop them.
    # Document uploads (same default storage as `photo` -> Railway Bucket).
    aadhar_front        = models.FileField(upload_to=employee_doc_upload_to, blank=True, null=True, validators=[_doc_ext_validator])
    aadhar_back         = models.FileField(upload_to=employee_doc_upload_to, blank=True, null=True, validators=[_doc_ext_validator])
    pan_card_doc        = models.FileField(upload_to=employee_doc_upload_to, blank=True, null=True, validators=[_doc_ext_validator])
    passport_doc        = models.FileField(upload_to=employee_doc_upload_to, blank=True, null=True, validators=[_doc_ext_validator])
    certificates        = models.FileField(upload_to=employee_doc_upload_to, blank=True, null=True, validators=[_doc_ext_validator])
    # SPIM Lite mobile-app authentication fields
    # mobile_app_password is kept for backward compatibility (admin UI display of
    # the initial generated password). mobile_password_hash is the source of
    # truth for authentication. Once an employee or admin resets the password,
    # mobile_app_password is cleared and only the hash remains.
    mobile_app_password            = models.CharField(max_length=50, blank=True, default='')
    employee_login_id              = models.CharField(max_length=50, blank=True, default='', db_index=True)
    employee_id_edit_count         = models.PositiveSmallIntegerField(default=0)
    mobile_password_hash           = models.CharField(max_length=255, blank=True, default='')
    mobile_password_reset_required = models.BooleanField(default=False)
    mobile_account_active          = models.BooleanField(default=True)
    designation      = models.CharField(max_length=100, blank=True, default='')
    department       = models.CharField(max_length=100, blank=True, default='')
    location         = models.CharField(max_length=100, blank=True, default='')
    site             = models.CharField(max_length=150, blank=True, default='')
    base_salary      = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Salary Type selector. 'base_salary' (default) preserves every existing
    # employee's payroll flow byte-for-byte. 'daily_basis' switches the
    # attendance-earnings formula in _compute_attendance_breakdown so
    # `base_salary` is interpreted as a per-day rate multiplied by paid
    # days (see employees/views.py). Non-base fields (OT / Advance /
    # Deductions / PF / Food) continue to work exactly as before.
    SALARY_TYPE_CHOICES = (
        ('base_salary', 'Base Salary'),
        ('daily_basis', 'Daily Basis'),
    )
    salary_type      = models.CharField(
        max_length=20, choices=SALARY_TYPE_CHOICES, default='base_salary',
    )
    # Manual-override flag: False = base_salary follows SalaryStructure(role + level).
    # Flipped to True the moment an admin types a value into Salary Edit that
    # differs from the configured base. Once True, Salary Config updates and
    # role/level changes do NOT overwrite base_salary automatically.
    salary_is_custom_override = models.BooleanField(default=False)
    # Vehicles are stored as Employee rows (their registration number lives in
    # `name`) but are surfaced in a separate "Vehicles" section across the
    # Employee Master, Salary Management, and Attendance Registry modules. This
    # flag drives that purely-visual split — no salary/attendance logic branches
    # on it. Indexed because those three modules filter on it on every render.
    # Backfilled from the Indian vehicle-registration regex in migration 0014;
    # admins can toggle it per-row via the Add/Edit form thereafter.
    is_vehicle       = models.BooleanField(default=False, db_index=True)
    # Employment Type. REGULAR (default) keeps every existing flow untouched.
    # CONTRACT employees get CONxxx ids and are listed in their own
    # "Contract Employees" section in Attendance and Salary; their attendance
    # and salary maths are identical to regular employees. A contract
    # employee is never a Vehicle.
    EMPLOYMENT_TYPE_CHOICES = (
        ('REGULAR',  'Regular Employee'),
        ('CONTRACT', 'Contract Employee'),
        # Paint Team: its own top-level category. Attendance only — never in
        # Salary Management, the Salary→Expense sync, or the Projects
        # Employees column (they get a separate "Paint Team" column).
        ('PAINT_TEAM', 'Paint Team'),
    )
    employment_type  = models.CharField(
        max_length=10, choices=EMPLOYMENT_TYPE_CHOICES, default='REGULAR', db_index=True,
    )
    fixed_allowance  = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    joining_date     = models.DateField(blank=True, null=True)
    status           = models.CharField(max_length=15, choices=STATUS, default='active')
    # Supabase Auth uuid. Populated automatically by the post_save signal in
    # employees/signals.py when mobile_app_password is set/changed. Can also
    # be bulk-populated via `python manage.py seed_supabase_auth`. NULL until
    # the first mobile_app_password is saved on this employee.
    auth_user_id     = models.UUIDField(null=True, blank=True, unique=True, db_index=True)
    admin_id         = models.CharField(max_length=20, db_index=True, default='PENDING')
    job_role         = models.ForeignKey(JobRole, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')
    created_by       = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='employees_created')
    modified_by      = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='employees_modified')
    created_at       = models.DateTimeField(auto_now_add=True)
    updated_at       = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        # DB-level guard: prevents the SPIM020 collision recurring where two
        # Employee rows shared employee_id under one admin_id, splitting
        # AttendanceRecord writes across pks. Backfill migration 0016 asserts
        # no dupes before AddConstraint runs.
        constraints = [
            models.UniqueConstraint(
                fields=['admin_id', 'employee_id'],
                condition=~models.Q(employee_id=''),
                name='uniq_employee_id_per_admin',
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def is_contract(self):
        return self.employment_type == 'CONTRACT' and not self.is_vehicle

    @property
    def is_paint_team(self):
        return self.employment_type == 'PAINT_TEAM' and not self.is_vehicle

    @property
    def has_bank_details(self):
        return hasattr(self, 'bank_details')

    @property
    def has_pf_details(self):
        return hasattr(self, 'pf_details')


class EmployeeDocument(models.Model):
    """One uploaded ID/KYC file. An employee can hold many files per doc_type.

    Scoping: there is deliberately no admin_id column; always reach these rows
    through an Employee that is already filtered by admin_id.
    """
    DOC_TYPES = (
        ('aadhar_front',   'Aadhar Front'),
        ('aadhar_back',    'Aadhar Back'),
        ('aadhar_pdf',     'Aadhar (PDF)'),
        ('pan_card',       'PAN Card'),
        ('passport_front', 'Passport Front'),
        ('passport_back',  'Passport Back'),
        ('passport_pdf',   'Passport (PDF)'),
        ('certificate',    'Certificate'),
    )
    # Allowed extensions per doc_type (enforced in the views; the model-level
    # validator below is the broad pdf/jpg/png superset).
    IMAGE_EXTS = ('jpg', 'jpeg', 'png')
    ALLOWED_EXTS = {
        'aadhar_front':   IMAGE_EXTS,
        'aadhar_back':    IMAGE_EXTS,
        'aadhar_pdf':     ('pdf',),
        'pan_card':       ('pdf', 'jpg', 'jpeg', 'png'),
        'passport_front': IMAGE_EXTS,
        'passport_back':  IMAGE_EXTS,
        'passport_pdf':   ('pdf',),
        'certificate':    ('pdf', 'jpg', 'jpeg', 'png'),
    }

    employee    = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='documents')
    doc_type    = models.CharField(max_length=20, choices=DOC_TYPES, db_index=True)
    file        = models.FileField(upload_to=employee_doc_upload_to, validators=[_doc_ext_validator])
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['doc_type', 'uploaded_at', 'id']

    @property
    def filename(self):
        import os
        return os.path.basename(self.file.name or '')

    def __str__(self):
        return f'{self.employee_id}:{self.doc_type}:{self.filename}'


class BankDetail(models.Model):
    STATUS = (
        ('verified', 'Verified'),
        ('pending', 'Pending Verification'),
        ('modified', 'Modified after verification'),
    )
    employee       = models.OneToOneField(Employee, on_delete=models.CASCADE, related_name='bank_details')
    bank_name      = models.CharField(max_length=150)
    account_holder = models.CharField(max_length=150)
    account_number = models.CharField(max_length=50)
    ifsc_code      = models.CharField(max_length=20)
    branch         = models.CharField(max_length=150, blank=True, default='')
    status         = models.CharField(max_length=20, choices=STATUS, default='pending')
    modified_by    = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='bank_details_modified')
    updated_at     = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.bank_name} - {self.employee.name}"


class PFDetail(models.Model):
    STATUS = (
        ('pending', 'Pending Details'),
        ('added', 'Details Added'),
    )
    employee              = models.OneToOneField(Employee, on_delete=models.CASCADE, related_name='pf_details')
    pf_number             = models.CharField(max_length=50, blank=True, default='')
    uan_number            = models.CharField(max_length=50, blank=True, default='')
    esic_number           = models.CharField(max_length=50, blank=True, default='')
    status                = models.CharField(max_length=20, choices=STATUS, default='pending')
    employee_contribution = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    employer_contribution = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    joining_date          = models.DateField(blank=True, null=True)
    modified_by           = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='pf_details_modified')
    updated_at            = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"PF - {self.employee.name}"


class SalaryUpdate(models.Model):
    admin_id             = models.CharField(max_length=20, db_index=True, default='PENDING')
    employee             = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='salary_history')
    month                = models.DateField()
    basic_salary         = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    extra_allowance      = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    ot_allowance         = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    advance_pay          = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_deduction      = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    net_pay              = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    pf_employer_snapshot = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    pf_employee_snapshot = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    food_allowance       = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    food_usage           = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_by           = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='salaries_created')
    created_at           = models.DateTimeField(auto_now_add=True)
    # Payslip generation lock (Task 4). A SalaryUpdate row holds the payroll
    # numbers as soon as admin processes salary, but the corresponding payslip
    # PDF/HTML download is only released to the employee once admin clicks
    # "Generate Payslip" in the Salary Manager.
    is_payslip_generated  = models.BooleanField(default=False)
    payslip_generated_at  = models.DateTimeField(null=True, blank=True)
    payslip_generated_by  = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='payslips_generated',
    )
    # HR "Reactivate expired downloads" override. When today (IST) <= this
    # date, is_download_active stays green even after the standard 15th-of-
    # next-month cutoff has passed. Cleared automatically by expiring past it.
    payslip_force_active_until = models.DateField(
        null=True, blank=True,
        help_text=(
            "If set and today <= this date, download stays green regardless "
            "of the 15th rule"
        ),
    )

    class Meta:
        verbose_name_plural = 'Salary Updates'
        ordering = ['-month']
        unique_together = (('employee', 'month'),)

    @property
    def is_download_active(self):
        """True while the payslip download button should render green.

        Delegates to accounts.cycle_utils.is_payslip_download_active so the
        15th-of-next-month rule and HR reactivation override live in one
        place shared with the salary_manager UI logic.
        """
        from accounts.cycle_utils import is_payslip_download_active
        if not self.is_payslip_generated:
            return False
        return is_payslip_download_active(
            self.payslip_generated_at, self.payslip_force_active_until,
        )

    @property
    def effective_total_deduction(self):
        """Manual deduction + employee PF — the figure Net Pay subtracts.

        Single source of truth for "Total Deduction" everywhere it is shown
        or applied (modal preview, save, salary report, mobile API). The
        stored `total_deduction` stays as the HR-entered manual amount and is
        never mutated to include PF, so re-saving a record is idempotent.
        """
        from decimal import Decimal
        return (Decimal(str(self.total_deduction or 0))
                + Decimal(str(self.pf_employee_snapshot or 0)))

    @property
    def food_adjustment(self):
        from decimal import Decimal
        return Decimal(str(self.food_allowance or 0)) - Decimal(str(self.food_usage or 0))

    def __str__(self):
        return f"{self.employee.name} - {self.month.strftime('%B %Y')}"

    def clean(self):
        super().clean()
        # Payroll for a month that hasn't started yet is always a data-entry
        # error. `month` is stored as first-of-month, so this rejects any
        # month whose 1st is after today IST.
        validate_not_future(self.month, "Salary month")

    def save(self, *args, **kwargs):
        validate_not_future(self.month, "Salary month")
        super().save(*args, **kwargs)


class EmployeeLevel(models.Model):
    """
    Per-tenant master list of Employee Levels (e.g. L1, L2, L3).

    Used by the Employee Add/Edit dropdown so admins can pre-create levels
    without having to first create a SalaryStructure. Salary configuration
    still uses (job_role + level) as the lookup key; this model simply
    enumerates the level values for the dropdown's "+ Add New" flow.
    """
    admin_id   = models.CharField(max_length=20, db_index=True, default='PENDING')
    name       = models.CharField(max_length=20)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering        = ['name']
        unique_together = (('admin_id', 'name'),)
        verbose_name        = 'Employee Level'
        verbose_name_plural = 'Employee Levels'

    def __str__(self):
        return self.name


class SalaryStructure(models.Model):
    """
    Role + Level salary configuration (Task 5).

    One row per (admin_id, job_role, level). Used to auto-fill an Employee's
    base_salary, fixed_allowance (food), and ot_allowance at creation when the
    Role + Level pair matches. Existing employees are unaffected; this is a
    lookup, not a runtime calculation.
    """
    admin_id        = models.CharField(max_length=20, db_index=True, default='PENDING')
    job_role        = models.ForeignKey(JobRole, on_delete=models.CASCADE, related_name='salary_structures')
    level           = models.CharField(max_length=20)
    base_salary     = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    food_allowance  = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    ot_allowance    = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    notes           = models.CharField(max_length=250, blank=True, default='')
    created_at      = models.DateTimeField(auto_now_add=True)
    updated_at      = models.DateTimeField(auto_now=True)

    class Meta:
        ordering        = ['job_role__name', 'level']
        unique_together = (('admin_id', 'job_role', 'level'),)
        verbose_name        = 'Salary Structure'
        verbose_name_plural = 'Salary Structures'

    def __str__(self):
        return f"{self.job_role.name} / {self.level}"
