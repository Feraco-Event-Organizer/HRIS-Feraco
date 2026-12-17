from django.core.management.base import BaseCommand

from django.db.models import Q

from apps.leaves.models import LeaveType
from apps.leaves.services import DISCONTINUED_LEAVE_CODES, DISCONTINUED_LEAVE_NAMES

# (code, name, kind, default_quota, max_days_per_request, min_tenure_months,
#  max_days_without_attachment, carry_forward_max, deducts_from_code, is_paid,
#  requires_attachment, description)
LEAVE_TYPES = [
    (
        'ANNUAL', 'Cuti Tahunan', 'LEAVE', 12, 3, 3, 0, 1, None, True, False,
        'Hak mulai setelah masa kerja 3 bulan; 1 hari/bulan sisa tahun berjalan, '
        '12 hari kerja/tahun berikutnya; maks 3 hari berturut-turut; carry forward maks 1 hari.',
    ),
    (
        'MATERNITY', 'Cuti Melahirkan', 'LEAVE', 0, 90, 0, 0, 0, None, True, False,
        '3 bulan, dapat diperpanjang maks 3 bulan dengan kondisi khusus dan surat dokter.',
    ),
    (
        'MARRIAGE', 'Cuti Menikah', 'LEAVE', 0, 3, 0, 0, 0, None, True, False,
        'Special leave, durasi 3 hari.',
    ),
    (
        'MISCARRIAGE', 'Cuti Keguguran', 'LEAVE', 0, 45, 0, 0, 0, None, True, True,
        '1,5 bulan atau sesuai surat dokter kandungan/bidan.',
    ),
    (
        'MEDICAL', 'Cuti Berobat', 'LEAVE', 0, 0, 0, 0, 0, 'ANNUAL', True, False,
        'Lab, check-up, kontrol; wajib beri tahu H-1 ke User dan HR; dihitung sebagai Cuti Tahunan.',
    ),
    (
        'VACCINE', 'Cuti Vaksin', 'LEAVE', 0, 1, 0, 0, 0, None, True, False,
        'Durasi 1/2 hari, terencana.',
    ),
    (
        'PATERNITY', 'Cuti Paternity', 'LEAVE', 0, 3, 0, 0, 0, None, True, False,
        'Pendampingan istri melahirkan/keguguran; 2 hari, maks 3 hari dengan persetujuan manajemen.',
    ),
    (
        'CHILD_CIRCUMCISION', 'Cuti Anak Karyawan Khitan', 'LEAVE', 0, 2, 0, 0, 0, None, True, False,
        'Durasi 2 hari.',
    ),
    (
        'SPECIAL', 'Cuti Special Leave', 'LEAVE', 0, 0, 0, 0, 0, None, True, False,
        'Cuti Tukar Hari, pendamping istri melahirkan/keguguran, keluarga dirawat inap, '
        'keluarga meninggal, cuti haji, dan ketentuan khusus lain sesuai approval management. '
        'Detail alasan diisi pada kolom alasan.',
    ),
]

PERMISSION_TYPES = [
    (
        'SICK', 'Izin Sakit', 'PERMISSION', 0, 0, 0, 1, 0, None, False, False,
        '1 hari tanpa surat dokter; termasuk cuti haid/dismenore; >1 hari membutuhkan surat dokter.',
    ),
    (
        'FAMILY', 'Izin Kepentingan Keluarga', 'PERMISSION', 0, 0, 0, 0, 0, None, False, False,
        'Izin untuk kepentingan keluarga.',
    ),
    (
        'PERSONAL', 'Izin Pribadi', 'PERMISSION', 0, 0, 0, 0, 0, None, False, False,
        'Izin untuk keperluan pribadi.',
    ),
    (
        'LATE', 'Izin Keterlambatan', 'PERMISSION', 0, 0, 0, 0, 0, None, False, False,
        'Izin datang terlambat / meninggalkan pekerjaan sebelum waktu kerja selesai.',
    ),
]

# Planned leave must be submitted at least 7 days ahead (paling lambat H-7).
# Applied on CREATE only — afterwards HR owns the value (re-seeding never
# overwrites it). Unplanned types (sakit, terlambat, melahirkan, keguguran,
# berobat) have no minimum.
MIN_NOTICE_DAYS = {
    'ANNUAL': 7,
    'MARRIAGE': 7,
    'VACCINE': 7,
    'PATERNITY': 7,
    'CHILD_CIRCUMCISION': 7,
    'SPECIAL': 7,
}

# Built-in categories (deleting them only deactivates — see LeaveTypeViewSet).
SEEDED_CODES = frozenset(row[0] for row in LEAVE_TYPES + PERMISSION_TYPES)

# Cuti Tidak Berbayar - no separate category; employees select a LEAVE category
# and note the unpaid nature in the reason field. Handled by HR when approving.
UNPAID_NOTE = (
    'Cuti Tidak Berbayar tidak memiliki kategori sendiri: mangkir, keperluan pribadi di luar '
    'kategori, sakit >1 hari tanpa surat dokter, dan alasan lain di luar cuti berbayar diajukan '
    'melalui kategori yang relevan dengan catatan pada alasan.'
)


class Command(BaseCommand):
    help = 'Seed default leave/permission categories with HR business rules (idempotent).'

    def handle(self, *args, **options):
        for row in LEAVE_TYPES + PERMISSION_TYPES:
            self._upsert(*row)
        # Cuti Tanpa Gaji is discontinued: keep rows (history) but never active.
        q = Q(code__in=DISCONTINUED_LEAVE_CODES)
        for name in DISCONTINUED_LEAVE_NAMES:
            q |= Q(name__iexact=name)
        deactivated = LeaveType.objects.filter(q, is_active=True).update(is_active=False)
        if deactivated:
            self.stdout.write(f'deactivated discontinued types: {deactivated}')
        self.stdout.write('NOTE: ' + UNPAID_NOTE)

    def _upsert(self, code, name, kind, quota, max_days, min_tenure,
                max_no_attach, carry, deducts_from, is_paid, requires_attachment, description):
        data = {
            'name': name,
            'kind': kind,
            'is_active': True,
            'default_quota': quota,
            'max_days_per_request': max_days or None,
            'min_tenure_months': min_tenure or None,
            'max_days_without_attachment': max_no_attach,
            'carry_forward_max': carry,
            'is_paid': is_paid,
            'requires_attachment': requires_attachment,
            'description': description,
        }
        obj, created = LeaveType.objects.get_or_create(
            code=code, defaults={**data, 'min_notice_days': MIN_NOTICE_DAYS.get(code, 0)},
        )
        if not created:
            # HR may deactivate ("hapus") a built-in category: keep it off.
            data.pop('is_active')
            # deducts_from ("potong kuota Cuti Tahunan") is set on CREATE only;
            # afterwards HR owns it (checkbox in Kategori), never re-pointed.
            changed = [f for f, v in data.items() if getattr(obj, f) != v]
            if changed:
                for f in changed:
                    setattr(obj, f, data[f])
                obj.save(update_fields=changed)
                self.stdout.write(f'updated: {code} ({", ".join(changed)})')
            else:
                self.stdout.write(f'exists: {code}')
        else:
            if deducts_from:
                target = LeaveType.objects.filter(code=deducts_from).first()
                if target:
                    obj.deducts_from = target
                    obj.save(update_fields=['deducts_from'])
            self.stdout.write(f'created: {code}')
