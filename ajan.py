import os
import re
import json
import time
import html
import ssl
import smtplib
import urllib.request
import urllib.parse
import urllib.error
import xml.etree.ElementTree as ET

from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from email.message import EmailMessage


# ============================================================
# AYARLAR
# ============================================================

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models/"
GITHUB_API = "https://api.github.com"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen")
GEMINI_FALLBACK_MODEL = os.getenv(
    "GEMINI_FALLBACK_MODEL", "gemini-3.8-flash"
)

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY", "")
GITHUB_OWNER = os.getenv(
    "GITHUB_REPOSITORY_OWNER",
    GITHUB_REPOSITORY.split("/")[0] if "/" in GITHUB_REPOSITORY else ""
)

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

TIMEOUT = 30
GEMINI_TIMEOUT = 180
MAX_ITEMS = 60

TURKEY_TZ = timezone(timedelta(hours=3))


def log(message):
    print(message, flush=True)


def now_tr():
    return datetime.now(TURKEY_TZ)


def parse_date(value):
    if not value:
        return None

    value = str(value).strip()

    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(TURKEY_TZ)
    except ValueError:
        pass

    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(value)
        return dt.astimezone(TURKEY_TZ)
    except Exception:
        return None


# ============================================================
# HTTP İSTEKLERİ - 3 DENEME
# ============================================================

def request_url(url, headers=None, data=None, timeout=TIMEOUT):
    request_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*"
    }

    if headers:
        request_headers.update(headers)

    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers=request_headers,
                method="POST" if data is not None else "GET"
            )

            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.read()

        except Exception as error:
            log(
                f"İstek hatası ({attempt + 1}/3): "
                f"{url[:100]} - {error}"
            )

            if attempt < 2:
                time.sleep(3)

    raise RuntimeError("Üç denemede de bağlantı kurulamadı: " + url)


def get_json(url, headers=None):
    raw = request_url(url, headers=headers)
    return json.loads(raw.decode("utf-8"))


# ============================================================
# DOSYALARI OKU
# ============================================================

def read_lines(filename):
    if not os.path.exists(filename):
        return []

    with open(filename, "r", encoding="utf-8-sig") as file:
        return [
            line.strip()
            for line in file
            if line.strip() and not line.strip().startswith("#")
        ]


# ============================================================
# HTML TEMİZLEME
# ============================================================

class TextExtractor(HTMLParser):

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg"):
            self.skip_depth = max(0, self.skip_depth - 1)

    def handle_data(self, data):
        if self.skip_depth == 0:
            text = data.strip()
            if text:
                self.parts.append(text)

    def get_text(self):
        return re.sub(r"\s+", " ", " ".join(self.parts)).strip()


def extract_text(raw, encoding="utf-8"):
    decoded = raw.decode(encoding, errors="replace")
    parser = TextExtractor()
    parser.feed(decoded)
    return parser.get_text()


# ============================================================
# HABER KAYITLARI
# ============================================================

items = []
source_status = {}


def add_item(title, url, date, source, description=""):
    title = html.unescape(str(title or "")).strip()
    title = re.sub(r"^[\s–—-]+", "", title)

    url = html.unescape(str(url or "")).strip()

    if not title or not url:
        return

    if url.startswith("/"):
        url = "https://www.resmigazete.gov.tr" + url

    if not url.startswith(("http://", "https://")):
        return

    description = re.sub(
        r"\s+", " ", html.unescape(str(description or ""))
    ).strip()[:200]

    parsed = parse_date(date)

    if parsed is None:
        parsed = now_tr()

    cutoff = now_tr() - timedelta(hours=24)

    if parsed < cutoff:
        return

    items.append({
        "title": title,
        "url": url,
        "date": parsed.strftime("%d.%m.%Y %H:%M"),
        "datetime": parsed,
        "source": source,
        "description": description
    })


def record_status(name, count=None, error=None):
    if error:
        source_status[name] = "Hata: " + str(error)
    else:
        source_status[name] = f"{count} madde"


# ============================================================
# 1. RESMÎ GAZETE
# ============================================================

class GazetteParser(HTMLParser):

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = False
        self.depth = 0
        self.current_url = None
        self.current_text = []
        self.results = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)

        if tag == "div" and "fihrist-item" in attrs.get("class", ""):
            self.active = True
            self.depth = 1

        elif self.active:
            if tag == "div":
                self.depth += 1

            if tag == "a" and attrs.get("href"):
                self.current_url = urllib.parse.urljoin(
                    "https://www.resmigazete.gov.tr",
                    attrs["href"]
                )

    def handle_data(self, data):
        if self.active and self.current_url:
            self.current_text.append(data)

    def handle_endtag(self, tag):
        if not self.active:
            return

        if tag == "a" and self.current_url:
            title = " ".join(self.current_text).strip()
            title = re.sub(r"^[\s–—-]+", "", title)

            if title:
                self.results.append((title, self.current_url))

            self.current_url = None
            self.current_text = []

        if tag == "div":
            self.depth -= 1

            if self.depth <= 0:
                self.active = False


def collect_gazette():
    name = "Resmî Gazete"

    try:
        today = now_tr().strftime("%Y-%m-%d")

        url = (
            "https://www.resmigazete.gov.tr/fihrist?tarih="
            + today
        )

        raw = request_url(url)

        parser = GazetteParser()
        parser.feed(raw.decode("utf-8", errors="replace"))

        count = 0

        for title, link in parser.results:
            add_item(
                title,
                link,
                now_tr().isoformat(),
                name,
                ""
            )
            count += 1

        record_status(name, count)

        log(f"Resmî Gazete: {count} madde alındı.")

    except Exception as error:
        record_status(name, error=error)
        log(f"Resmî Gazete okunamadı: {error}")


# ============================================================
# 2. RSS KAYNAKLARI
# ============================================================

def local_name(tag):
    return tag.split("}")[-1].lower()


def child_text(element, names):
    for child in element.iter():
        if local_name(child.tag) in names:
            if child.text:
                return child.text.strip()
    return ""


def parse_rss(raw, source, limit):
    root = ET.fromstring(raw)
    results = []

    for element in root.iter():
        if local_name(element.tag) not in ("item", "entry"):
            continue

        title = child_text(element, {"title"})
        description = child_text(
            element, {"description", "summary", "content"}
        )
        date = child_text(
            element,
            {"pubdate", "published", "updated", "date"}
        )

        link = ""

        for child in element:
            if local_name(child.tag) == "link":
                link = (
                    child.attrib.get("href")
                    or child.text
                    or ""
                ).strip()

                if link:
                    break

        if not link:
            link = child_text(element, {"guid", "id"})

        if link.startswith(("http://", "https://")):
            results.append({
                "title": title,
                "url": link,
                "date": date,
                "description": description
            })

        if len(results) >= limit:
            break

    return results


def collect_rss(url, source, limit):
    raw = request_url(url)
    entries = parse_rss(raw, source, limit)

    count = 0

    for entry in entries:
        add_item(
            entry["title"],
            entry["url"],
            entry["date"],
            source,
            entry["description"]
        )
        count += 1

    return count


def collect_ogm():
    name = "OGM Duyuru ve Haberler"

    try:
        count = collect_rss(
            "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml",
            name,
            15
        )

        record_status(name, count)
        log(f"OGM RSS: {count} madde alındı.")

    except Exception as error:
        record_status(name, error=error)
        log(f"OGM RSS hatası: {error}")


# ============================================================
# 3. GOOGLE HABERLER
# ============================================================

def collect_google_news(interests):
    name = "Google Haberler"
    total = 0
    errors = []

    for interest in interests:
        try:
            query = urllib.parse.quote(interest)

            url = (
                "https://news.google.com/rss/search?q="
                + query
                + "+when:1d&hl=tr&gl=TR&ceid=TR:tr"
            )

            count = collect_rss(
                url,
                "Google Haberler - " + interest,
                5
            )

            total += count

        except Exception as error:
            errors.append(f"{interest}: {error}")

    if errors:
        record_status(
            name,
            error=f"{total} madde alındı; " + "; ".join(errors)
        )
    else:
        record_status(name, total)

    log(f"Google Haberler: {total} madde alındı.")


# ============================================================
# 4. EK RSS KAYNAKLARI
# ============================================================

def collect_extra_rss():
    urls = read_lines("kaynaklar.txt")

    if not urls:
        record_status("Ek RSS kaynakları", 0)
        log("Ek RSS kaynakları yok, atlandı.")
        return

    total = 0
    errors = []

    for url in urls:
        try:
            count = collect_rss(url, url, 10)
            total += count

        except Exception as error:
            errors.append(f"{url}: {error}")

    if errors:
        record_status(
            "Ek RSS kaynakları",
            error=f"{total} madde alındı; " + "; ".join(errors)
        )
    else:
        record_status("Ek RSS kaynakları", total)

    log(f"Ek RSS kaynakları: {total} madde alındı.")


# ============================================================
# 5. TEKRAR EDEN HABERLERİ AYIKLA
# ============================================================

def github_headers():
    return {
        "Authorization": "Bearer " + GITHUB_TOKEN,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"
    }


def get_previous_links():
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        raise RuntimeError("GitHub API ortam değişkenleri eksik.")

    url = (
        f"{GITHUB_API}/repos/{GITHUB_REPOSITORY}"
        "/issues?state=all&per_page=7"
    )

    data = get_json(url, github_headers())

    links = set()

    for issue in data:
        if issue.get("pull_request"):
            continue

        body = issue.get("body") or ""

        for link in re.findall(r"https?://[^\s<>\"')\]]+", body):
            links.add(link.rstrip(".,;:!?"))

    return links


def remove_duplicates():
    unique = {}
    for item in items:
        unique.setdefault(item["url"], item)

    return list(unique.values())


def filter_previous():
    try:
        previous_links = get_previous_links()

        filtered = [
            item for item in items
            if item["url"] not in previous_links
        ]

        log(
            f"Önceki 7 issue kontrol edildi. "
            f"{len(items) - len(filtered)} tekrar çıkarıldı."
        )

        return filtered

    except Exception as error:
        log(f"Tekrar kontrolü yapılamadı: {error}")
        source_status["GitHub tekrar kontrolü"] = "Hata: " + str(error)
        return list(items)


# ============================================================
# 6. GEMINI İSTEĞİ
# ============================================================

def gemini_call(prompt, model):
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY tanımlanmamış.")

    url = (
        BASE_URL
        + urllib.parse.quote(model, safe="")
        + ":generateContent"
    )

    payload = {
        "contents": [{
            "parts": [{"text": prompt}]
        }]
    }

    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json"
    }

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    raw = request_url(
        url,
        headers=headers,
        data=data,
        timeout=GEMINI_TIMEOUT
    )

    response = json.loads(raw.decode("utf-8"))

    parts = response["candidates"][0]["content"]["parts"]

    result = "".join(
        part.get("text", "")
        for part in parts
    )

    if not result.strip():
        raise RuntimeError("Gemini boş cevap döndürdü.")

    return result


def gemini_with_fallback(prompt):
    models = [
        GEMINI_MODEL,
        GEMINI_FALLBACK_MODEL
    ]

    errors = []

    for model_index, model in enumerate(models):

        attempts = 3 if model_index == 0 else 1

        for attempt in range(attempts):
            try:
                log(f"Gemini modeli deneniyor: {model}")
                result = gemini_call(prompt, model)

                return result, model

            except Exception as error:
                errors.append(f"{model}: {error}")

                log(
                    f"Gemini hatası ({model}, "
                    f"{attempt + 1}/{attempts}): {error}"
                )

                if attempt < attempts - 1:
                    time.sleep(20)

    raise RuntimeError("Gemini bağlantı hatası: " + " | ".join(errors))


# ============================================================
# 7. GEMINI İLE HABER SEÇİMİ
# ============================================================

def select_items(interests, candidates):
    if not candidates:
        return {}, None

    prompt_items = []

    for index, item in enumerate(candidates, start=1):
        prompt_items.append({
            "numara": index,
            "baslik": item["title"],
            "kaynak": item["source"],
            "tarih": item["date"],
            "aciklama": item["description"]
        })

    prompt = f"""
Sen deneyimli bir eğitim politikaları ve teknoloji
haber editörüsün.

İLGİ ALANLARI:
{json.dumps(interests, ensure_ascii=False)}

HABER LİSTESİ:
{json.dumps(prompt_items, ensure_ascii=False)}

GÖREV:
1. Her ilgi alanı için en ilgili en fazla 3 haberi seç.
2. Toplam seçilen haber sayısı en fazla 10 olsun.
3. Aynı haberi gereksiz yere farklı alanlarda tekrar seçme.
4. Eğitim politikaları, mevzuat, öğretmen hakları,
   sınavlar ve eğitim teknolojileriyle doğrudan ilişkili
   haberleri önceliklendir.
5. Yalnızca yukarıdaki numaraları kullan.
6. Haber uydurma ve listede bulunmayan numara üretme.
7. İlgili haber bulunmayan alanları da JSON çıktısına ekle.

YANIT:
Yalnızca geçerli JSON döndür. Açıklama, Markdown
ve kod bloğu kullanma.

Biçim:
[
  {{
    "ilgi_alani": "İlgi alanı",
    "maddeler": [1, 2]
  }}
]
"""

    log("Gemini haber seçimi yapıyor...")

    response, model = gemini_with_fallback(prompt)

    match = re.search(r"\[[\s\S]*\]", response)

    if not match:
        raise RuntimeError("Gemini geçerli JSON listesi döndürmedi.")

    selected_json = json.loads(match.group(0))

    if not isinstance(selected_json, list):
        raise RuntimeError("Gemini seçim formatı geçersiz.")

    selected = {}
    valid_numbers = set(range(1, len(candidates) + 1))
    total = 0
    used_numbers = set()

    valid_interests = set(interests)

    for group in selected_json:
        interest = group.get("ilgi_alani", "")

        if interest not in valid_interests:
            continue

        numbers = []

        for number in group.get("maddeler", []):
            if (
                isinstance(number, int)
                and not isinstance(number, bool)
                and number in valid_numbers
                and number not in used_numbers
                and len(numbers) < 3
                and total < 10
            ):
                numbers.append(number)
                used_numbers.add(number)
                total += 1

        selected[interest] = numbers

    for interest in interests:
        selected.setdefault(interest, [])

    log(f"Gemini {total} haber seçti. Model: {model}")

    return selected, model


# ============================================================
# 8. SEÇİLEN SAYFALARIN İÇERİĞİNİ AL
# ============================================================

def fetch_article(item):
    url = item["url"]

    try:
        raw = request_url(url)

        if "/eskiler/" in urllib.parse.urlparse(url).path:
            text = extract_text(raw, "windows-1254")
        else:
            try:
                text = extract_text(raw, "utf-8")
                if "\ufffd" in text:
                    raise UnicodeError("UTF-8 karakter hatası")
            except Exception:
                text = extract_text(raw, "windows-1254")

        return text[:1500]

    except Exception as error:
        log(f"Sayfa açılamadı: {url} - {error}")
        return ""


# ============================================================
# 9. GEMINI İLE TÜRKÇE BÜLTEN OLUŞTUR
# ============================================================

def create_newsletter(interests, selected, candidates):
    selected_items = []

    for interest in interests:
        for number in selected.get(interest, []):
            item = candidates[number - 1]

            content = fetch_article(item)

            selected_items.append({
                "ilgi_alani": interest,
                "baslik": item["title"],
                "baglanti": item["url"],
                "kaynak": item["source"],
                "tarih": item["date"],
                "aciklama": item["description"],
                "icerik": content
            })

    if not selected_items:
        return None, None

    prompt = f"""
Sen profesyonel bir Türkçe haber editörüsün.

Aşağıdaki haberleri kullanarak kişiselleştirilmiş
bir günlük eğitim ve teknoloji bülteni hazırla.

HABERLER:
{json.dumps(selected_items, ensure_ascii=False)}

İSTENEN BİÇİM:

Her ilgi alanını şu şekilde ara başlık yap:

### İlgi alanı

Her haber için:

*[Başlık](bağlantı)* Kaynak adı · tarih

Ardından 2-3 cümlelik Türkçe özet yaz.

Özetin son cümlesi mutlaka haberin
"Bu neden benim için önemli?" sorusuna cevap versin.

KURALLAR:

1. Yalnızca verilen metinlere dayan.
2. Bilgi, tarih, sayı, kişi veya kurum uydurma.
3. Başlıkları ve bağlantıları aynen koru.
4. Yabancı dildeki haberleri Türkçe özetle.
5. İçeriği alınamayan haberlerde yalnızca verilen
   başlık ve kısa açıklamadan yararlan.
6. Önemli mevzuat ve eğitim politikası değişikliklerini
   açık ve anlaşılır biçimde aktar.
7. Gereksiz tekrar ve genel ifadeler kullanma.
8. Her ilgi alanı için başlık oluştur.
9. Haber bulunmayan ilgi alanına tam olarak:
   Bugün yeni bir şey yok.
   yaz.
10. Çıktı yalnızca Markdown olsun.

İlgi alanları:
{json.dumps(interests, ensure_ascii=False)}
"""

    log("Gemini Türkçe bülteni hazırlıyor...")

    response, model = gemini_with_fallback(prompt)

    return response.strip(), model


# ============================================================
# 10. KAYNAK DURUMU
# ============================================================

def source_report():
    lines = ["## Kaynak durumu", ""]

    for name, status in source_status.items():
        lines.append(f"- **{name}:** {status}")

    return "\n".join(lines)


def item_list_report(candidates, limit=20):
    lines = ["## Toplanan başlıklar", ""]

    for item in candidates[:limit]:
        lines.append(
            f"- [{item['title']}]({item['url']}) "
            f"({item['source']})"
        )

    if not candidates:
        lines.append("- Hiç haber toplanamadı.")

    return "\n".join(lines)


# ============================================================
# 11. GITHUB ISSUE AÇ
# ============================================================

def create_issue(title, body):
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        raise RuntimeError("GitHub değişkenleri eksik.")

    url = (
        f"{GITHUB_API}/repos/{GITHUB_REPOSITORY}/issues"
    )

    payload = {
        "title": title,
        "body": body
    }

    if GITHUB_OWNER:
        payload["assignees"] = [GITHUB_OWNER]

    headers = github_headers()
    headers["Content-Type"] = "application/json"

    raw = request_url(
        url,
        headers=headers,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8")
    )

    issue = json.loads(raw.decode("utf-8"))

    log("GitHub issue oluşturuldu: " + issue["html_url"])

    return issue


# ============================================================
# 12. E-POSTA
# ============================================================

def markdown_to_html(markdown):
    escaped = html.escape(markdown)

    escaped = re.sub(
        r"\*\[(.*?)\]\((https?://[^ )]+)\)\*",
        r'<strong><a href="\2">\1</a></strong>',
        escaped
    )

    escaped = re.sub(
        r"\[(.*?)\]\((https?://[^ )]+)\)",
        r'<a href="\2">\1</a>',
        escaped
    )

    escaped = re.sub(
        r"^### (.+)$",
        r"<h3>\1</h3>",
        escaped,
        flags=re.MULTILINE
    )

    escaped = re.sub(
        r"^## (.+)$",
        r"<h2>\1</h2>",
        escaped,
        flags=re.MULTILINE
    )

    escaped = re.sub(
        r"^- (.+)$",
        r"<li>\1</li>",
        escaped,
        flags=re.MULTILINE
    )

    escaped = re.sub(
        r"(?<!\n)\n(?!\n)",
        "<br>",
        escaped
    )

    escaped = re.sub(
        r"\n\n",
        "</p><p>",
        escaped
    )

    return (
        "<html><body style='font-family:Arial,sans-serif;"
        "line-height:1.6;color:#222'>"
        "<p>" + escaped + "</p>"
        "</body></html>"
    )


def send_email(title, body, issue_url):
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        log("Gmail bilgileri yok. E-posta gönderimi atlandı.")
        return

    message = EmailMessage()
    message["Subject"] = title
    message["From"] = GMAIL_ADDRESS
    message["To"] = GMAIL_ADDRESS

    full_body = body + "\n\nBülten arşivi:\n" + issue_url

    message.set_content(full_body)

    html_body = markdown_to_html(body)

    html_body += (
        "<hr><p><a href='"
        + html.escape(issue_url, quote=True)
        + "'>GitHub bülten arşivini görüntüle</a></p>"
    )

    message.add_alternative(html_body, subtype="html")

    try:
        context = ssl.create_default_context()

        with smtplib.SMTP_SSL(
            "smtp.gmail.com",
            465,
            context=context,
            timeout=30
        ) as server:

            server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            server.send_message(message)

        log("Günlük bülten Gmail adresine gönderildi.")

    except Exception as error:
        log(f"E-posta gönderilemedi: {error}")


# ============================================================
# 13. ANA İŞ AKIŞI
# ============================================================

def main():

    log("=" * 55)
    log("GECE AJANI BAŞLATILDI")
    log("=" * 55)

    today = now_tr()
    title_date = today.strftime("%d.%m.%Y")

    issue_title = "Günlük bülten - " + title_date

    interests = read_lines("ilgi_alanlari.txt")

    if not interests:
        raise RuntimeError("ilgi_alanlari.txt boş veya bulunamadı.")

    log(f"{len(interests)} ilgi alanı okundu.")

    # Kaynakları tara

    log("Resmî Gazete okunuyor...")
    collect_gazette()

    log("OGM RSS okunuyor...")
    collect_ogm()

    log("Google Haberler taranıyor...")
    collect_google_news(interests)

    log("Ek RSS kaynakları okunuyor...")
    collect_extra_rss()

    # Tekrarları ayıkla

    global items

    items = remove_duplicates()

    log(f"Tekrarsız toplam {len(items)} madde toplandı.")

    items = filter_previous()

    # En fazla 60 madde

    items.sort(
        key=lambda item: item["datetime"],
        reverse=True
    )

    candidates = items[:MAX_ITEMS]

    log(f"Gemini'ye {len(candidates)} madde gönderilecek.")

    # Gemini yoksa rapor oluştur

    if not GEMINI_API_KEY:
        error_message = "GEMINI_API_KEY tanımlanmamış."

        body = (
            "# Gemini'ye ulaşılamadı\n\n"
            + error_message
            + "\n\n"
            + source_report()
            + "\n\n"
            + item_list_report(candidates)
        )

        issue = create_issue(issue_title, body)

        log("Gemini anahtarı bulunamadı. Hata raporu açıldı.")
        return

    # Birinci Gemini çağrısı: seçim

    try:
        selected, selection_model = select_items(
            interests,
            candidates
        )

    except Exception as error:

        body = (
            "# Gemini'ye ulaşılamadı\n\n"
            + f"**Hata:** {error}\n\n"
            + "**Denemede kullanılan modeller:** "
            + f"{GEMINI_MODEL}, {GEMINI_FALLBACK_MODEL}\n\n"
            + source_report()
            + "\n\n"
            + item_list_report(candidates)
        )

        issue = create_issue(issue_title, body)

        log("Gemini seçim hatası. Hata raporu açıldı.")
        return

    total_selected = sum(len(v) for v in selected.values())

    if total_selected == 0:
        log("Gemini seçilecek haber bulamadı.")

        body = (
            "# Günlük bülten\n\n"
            + "\n".join(
                f"### {interest}\n\nBugün yeni bir şey yok."
                for interest in interests
            )
            + "\n\n"
            + source_report()
        )

        issue = create_issue(issue_title, body)

        send_email(issue_title, body, issue["html_url"])
        return

    # Seçimden sonra bekle

    log("Gemini çağrıları arasında 5 saniye bekleniyor...")
    time.sleep(5)

    # İkinci Gemini çağrısı: özet

    try:
        newsletter, summary_model = create_newsletter(
            interests,
            selected,
            candidates
        )

        if not newsletter:
            raise RuntimeError("Gemini bülten içeriği oluşturamadı.")

    except Exception as error:

        body = (
            "# Gemini'ye ulaşılamadı\n\n"
            + f"**Özet oluşturma hatası:** {error}\n\n"
            + f"**Seçim modeli:** {selection_model}\n\n"
            + source_report()
            + "\n\n"
            + item_list_report(candidates)
        )

        issue = create_issue(issue_title, body)

        log("Gemini özet hatası. Hata raporu açıldı.")
        return

    # Sonuç raporu

    body = (
        "# Günlük Eğitim ve Teknoloji Bülteni\n\n"
        + f"**Tarih:** {title_date}\n\n"
        + f"**Seçim modeli:** {selection_model}\n\n"
        + f"**Özet modeli:** {summary_model}\n\n"
        + newsletter
        + "\n\n"
        + source_report()
    )

    # Önce issue açılır, sonra e-postaya bağlantı eklenir.

    issue = create_issue(issue_title, body)

    # E-posta gönder

    send_email(issue_title, body, issue["html_url"])

    log("=" * 55)
    log("GECE AJANI BAŞARIYLA TAMAMLANDI")
    log("=" * 55)


if __name__ == "__main__":
    try:
        main()

    except Exception as error:
        log(f"KRİTİK HATA: {error}")
        raise
