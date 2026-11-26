# روال‌های دستی دروازه G1 (زیرساخت)

این دو تست دستی هستند و خودکار اجرا نمی‌شوند. نتیجه هر کدام باید در بخش «ثبت نتیجه» همین فایل، با تاریخ، نسخه کد و امضای مسئول، ثبت شود.

**مسئول تأیید:** Ali Zamani

---

## T-01: نصب تکرارپذیر روی VM تازه

**هدف:** ثابت کنیم نصب از صفر روی یک سرور تازه، با مستندات و بدون مداخله‌ی پنهان، انجام می‌شود، و اجرای دوباره‌ی آن داده و تنظیمات را تغییر نمی‌دهد.

**شرط عبور:** اجرای اول و دوم هر دو با کد خروج صفر تمام شوند، فایل `azmoon.env` بین اجرای دوم و سوم تغییر نکند، و داده‌ها بین اجرای دوم و سوم یکسان بمانند.

### ۱. آماده‌سازی VM

- یک VM تازه با Ubuntu 26، با همان مشخصات Staging سطح ۱ (۱۶ vCPU، ۳۲ GB، NVMe حداقل ۲۰۰ GB).
- روی VM یک LV جدا با نام `azmoon-media` برای `/var/lib/azmoon/media` بسازید، با ext4 و `noatime`، و آن را در `/etc/fstab` ثبت کنید.
- گواهی دامنه را در `/etc/ssl/azmoon/fullchain.pem` و `/etc/ssl/azmoon/privkey.pem` قرار دهید.
- دامنه‌ی تست را در `/etc/hosts` به `127.0.0.1` وصل کنید (یا از DNS داخلی استفاده کنید).
- دسترسی به GitHub با کلید deploy فقط‌خواندنی.

> **یادآوری:** اگر VM تازه دامنه‌ی متفاوتی دارد، `AZMOON_DOMAIN` را در همه‌ی دستورها تنظیم کنید. هدف این تست دامنه‌ی Staging نیست، بلکه تکرارپذیری نصب است.

### ۲. اجرای اول: ساخت env

```bash
cd ~/azmoon-bootstrap           # یا مسیر کلون تازه
git clone git@github-azmoon:alizamani78/azmoon.git ~/azmoon-bootstrap
cd ~/azmoon-bootstrap
chmod +x infrastructure/scripts/server.sh

export AZMOON_ENV=staging AZMOON_DOMAIN=azmoonstage.razaviedu.ir
export AZMOON_REPO_URL=git@github-azmoon:alizamani78/azmoon.git AZMOON_BRANCH=main
export LMS_IP=192.168.95.122
export DB_PASSWORD="$(openssl rand -base64 30 | tr -d '/+=')"

sudo -E ./infrastructure/scripts/server.sh install; echo "exit=$?"
```

**انتظار:** پایان با پیام `created /etc/azmoon/azmoon.env from template` و کد خروج غیرصفر. این رفتار عمدی است، چون secrets باید پر شوند.

### ۳. پر کردن secrets

مقادیر زیر را در `/etc/azmoon/azmoon.env` تنظیم کنید:
- `DJANGO_SECRET_KEY`، `LMS_HMAC_SECRET` و رمز `DATABASE_URL` را تولید کنید.
- `OLD_FILE_VERSION_RETENTION_DAYS` را عددی بگذارید که ادمین تعیین کرده است.
- role و database و `userlist.txt` را برای PgBouncer مطابق بخش ۸ همین فایل بسازید.

### ۴. اجرای دوم: نصب کامل

```bash
sudo -E ./infrastructure/scripts/server.sh install; echo "exit=$?"
```

**انتظار:** کد خروج `0`، پیام `health check OK` و `install finished`.

### ۵. ثبت وضعیت پیش از اجرای سوم

```bash
sha256sum /etc/azmoon/azmoon.env | tee /root/t01-env-before.sha256
sudo -u postgres psql -d azmoon -tAc "select count(*) from auth_user" | tee /root/t01-users-before.txt
readlink /opt/azmoon/current | tee /root/t01-current-before.txt
```

### ۶. اجرای سوم: نصب تکرار

```bash
sudo -E ./infrastructure/scripts/server.sh install; echo "exit=$?"
```

### ۷. بررسی تکرارپذیری

```bash
sha256sum -c /root/t01-env-before.sha256
sudo -u postgres psql -d azmoon -tAc "select count(*) from auth_user" | diff - /root/t01-users-before.txt && echo "users unchanged"
curl -fsS http://127.0.0.1:8000/health/; echo
systemctl is-active azmoon-api azmoon-celery-exam azmoon-celery-ocr
```

**انتظار:** `OK` برای checksum، `users unchanged`، health با همه‌ی بخش‌ها `ok`، و سه سرویس `active`.

### ۸. یادداشت: گام‌های دستی باقی‌مانده

در این نسخه‌ی اسکریپت، دو گام زیر هنوز **خودکار نیستند** و باید پیش از اجرای سوم دستی انجام شوند:
- ساخت `/etc/pgbouncer/userlist.txt`
- نصب `/etc/pgbouncer/pgbouncer.ini` (اگر تغییر کرده باشد)

اگر این گام‌ها در اجرای دوم دستی بودند، T-01 **شرط تکرارپذیری کامل** را ندارد. یا باید این گام‌ها به اسکریپت اضافه شوند، یا باید در گزارش به‌عنوان «گام دستی مستند» ثبت شوند. توصیه: اضافه کردن به اسکریپت پیش از بستن G1.

---

## U-05: شکست migration بدون آسیب به داده یا کد

**هدف:** وقتی یک migration شکست می‌خورد، کد قبلی فعال بماند، داده تغییر نکند، و بکاپ قبل از اجرا ساخته شده باشد.

**شرط عبور:** `update` با کد خروج غیرصفر پایان یابد، `current` به همان release قبلی اشاره کند، health همچنان `200` باشد، و تعداد ردیف‌های `auth_user` تغییر نکرده باشد.

> **هشدار:** این تست یک migration عمداً شکسته به کد اضافه می‌کند. این کار **فقط روی یک شاخه‌ی موقت** (`u05-broken-migration`) انجام شود، نه `main`.

### ۱. ساخت شاخه‌ی موقت با migration شکسته (روی کامپیوتر خودتان)

```bash
cd /path/to/azmoon-repo
git checkout -b u05-broken-migration
```

یک migration در اپ `core` بسازید، مثلاً `backend/core/migrations/0001_u05_broken.py`، که پیش از خطا یک جدول موقت بسازد و سپس خطا بدهد:

```python
from django.db import migrations

def fail(apps, schema_editor):
    schema_editor.execute("CREATE TABLE u05_probe (id int)")
    raise RuntimeError("U-05: intentional migration failure")

class Migration(migrations.Migration):
    dependencies = []
    operations = [migrations.RunPython(fail, migrations.RunPython.noop)]
```

> **توجه:** این فایل را به‌صورت دستی به `core/migrations/` اضافه کنید. `dependencies` را طوری تنظیم کنید که migration بعدی `core` نداشته باشیم، یا آخرین migration موجود را در `dependencies` بگذارید.

سپس push کنید:

```bash
git add backend/core/migrations/0001_u05_broken.py
git commit -m "U-05: intentionally broken migration (test only)"
git push origin u05-broken-migration
```

### ۲. ثبت وضعیت پیش از اجرا (روی سرور)

```bash
readlink /opt/azmoon/current | tee /root/u05-current-before.txt
sudo -u postgres psql -d azmoon -tAc "select count(*) from auth_user" | tee /root/u05-users-before.txt
sudo ~/azmoon-bootstrap/infrastructure/scripts/server.sh backup
```

### ۳. اجرای update با شاخه‌ی شکسته

```bash
export AZMOON_REPO_URL=git@github-azmoon:alizamani78/azmoon.git
export AZMOON_BRANCH=u05-broken-migration
cd ~/azmoon-bootstrap
bash ./infrastructure/scripts/server.sh update; echo "exit=$?"
```

**انتظار:** کد خروج غیرصفر. پیام شکست migration در خروجی، و نه `update finished`.

### ۴. بررسی

```bash
readlink /opt/azmoon/current | diff - /root/u05-current-before.txt && echo "code unchanged"
sudo -u postgres psql -d azmoon -tAc "select count(*) from auth_user" | diff - /root/u05-users-before.txt && echo "data unchanged"
sudo -u postgres psql -d azmoon -tAc "select to_regclass('u05_probe')"   # باید خروجی خالی (NULL) باشد
curl -fsS http://127.0.0.1:8000/health/; echo
systemctl is-active azmoon-api azmoon-celery-exam azmoon-celery-ocr
ls -lh /var/backups/azmoon/ | tail -3
```

**انتظار:**
- `code unchanged`، `data unchanged`
- جدول `u05_probe` وجود ندارد (تراکنش PostgreSQL برای migration کامل برگشت)
- health `200` و سه سرویس `active`
- یک بکاپ جدید در `/var/backups/azmoon/` دیده شود

### ۵. پاک‌سازی

```bash
git -C ~/azmoon-bootstrap checkout main
git -C /path/to/azmoon-repo checkout main
git -C /path/to/azmoon-repo push origin --delete u05-broken-migration
git -C /path/to/azmoon-repo branch -D u05-broken-migration
rm -f /root/u05-*.txt
```

> **یادآوری:** release شکست‌خورده در `/opt/azmoon/releases/` می‌ماند. پاک‌سازی بعدی `update` آن را حذف می‌کند، یا می‌توانید دستی پاک کنید. داده و بکاپ‌ها را حذف نکنید.

---

## ثبت نتیجه

| تست | تاریخ | نسخه کد (commit) | نتیجه (پاس/شکست) | مسئول | امضا |
|---|---|---|---|---|---|
| T-01 | | | | Ali Zamani | |
| U-05 | | | | Ali Zamani | |

**یادداشت‌ها و خطاهای باز:**

-
