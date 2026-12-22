import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.message import EmailMessage
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_FALLBACK_MODEL = "gemini-3.8-flash"
MAX_ITEMS = 60
MAX_SUMMARY_CHARS = 200
MAX_ARTICLE_TEXT_CHARS = 1500


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self.parts.append(text)

    def get_text(self) -> str:
        raw = " ".join(self.parts)
        return re.sub(r"\s+", " ", html.unescape(raw)).strip()


class FihristParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, str]] = []
        self._item_depth = 0
        self._in_link = False
        self._current_href = ""
        self._link_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "div" and self._item_depth == 0:
            classes = attr_map.get("class", "").split()
            if "fihrist-item" in classes:
                self._item_depth = 1
                return
        if self._item_depth > 0:
            if tag_l == "div":
                self._item_depth += 1
            elif tag_l == "a" and not self._in_link:
                self._in_link = True
                self._current_href = attr_map.get("href", "").strip()
                self._link_parts = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._item_depth > 0:
            if tag_l == "a" and self._in_link:
                title = re.sub(r"\s+", " ", html.unescape(" ".join(self._link_parts))).strip()
                title = re.sub(r"^[–—\-]+\s*", "", title).strip()
                if self._current_href and title:
                    self.items.append((title, self._current_href))
                self._in_link = False
                self._current_href = ""
                self._link_parts = []
            elif tag_l == "div":
                self._item_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._link_parts.append(data)


def log(message: str) -> None:
    print(message, flush=True)


def get_turkey_now() -> datetime.datetime:
    tz = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.now(tz)


def read_lines_file(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def fetch_bytes(url: str, timeout: int = 30, retries: int = 2, headers: dict[str, str] | None = None) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(str(last_err))


def decode_html(raw: bytes, force_windows_1254: bool = False) -> str:
    if force_windows_1254:
        return raw.decode("windows-1254", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("windows-1254", errors="replace")


def clean_summary(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:MAX_SUMMARY_CHARS]


def extract_rss_items(raw: bytes, source_name: str, limit: int, default_date: str) -> list[dict]:
    root = ET.fromstring(raw)
    items: list[dict] = []

    rss_nodes = root.findall(".//item")
    entry_nodes = root.findall(".//{http://www.w3.org/2005/Atom}entry")
    nodes = rss_nodes if rss_nodes else entry_nodes

    for node in nodes[:limit]:
        title = ""
        link = ""
        pub_date = default_date
        desc = ""

        title_el = node.find("title")
        if title_el is None:
            title_el = node.find("{http://www.w3.org/2005/Atom}title")
        if title_el is not None and title_el.text:
            title = title_el.text.strip()

        link_el = node.find("link")
        if link_el is not None:
            link = (link_el.text or link_el.attrib.get("href") or "").strip()
        else:
            atom_link = node.find("{http://www.w3.org/2005/Atom}link")
            if atom_link is not None:
                link = (atom_link.attrib.get("href") or atom_link.text or "").strip()

        for tag in ("pubDate", "dc:date", "updated", "{http://www.w3.org/2005/Atom}updated"):
            el = node.find(tag)
            if el is not None and el.text and el.text.strip():
                pub_date = el.text.strip()[:25]
                break

        for tag in ("description", "summary", "{http://www.w3.org/2005/Atom}summary"):
            el = node.find(tag)
            if el is not None and el.text and el.text.strip():
                desc = el.text.strip()
                break

        if title and link:
            items.append(
                {
                    "title": re.sub(r"\s+", " ", html.unescape(title)).strip(),
                    "url": link,
                    "date": pub_date,
                    "source": source_name,
                    "summary": clean_summary(desc),
                }
            )
    return items


def fetch_resmi_gazete(date_str: str, status_log: list[str]) -> list[dict]:
    log("Resmî Gazete okunuyor...")
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_str}"
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        text = decode_html(raw, force_windows_1254=False)
        parser = FihristParser()
        parser.feed(text)
        items = []
        for title, href in parser.items:
            full_url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
            items.append(
                {
                    "title": title,
                    "url": full_url,
                    "date": date_str,
                    "source": "Resmî Gazete",
                    "summary": "",
                }
            )
        log(f"{len(items)} madde alındı (Resmî Gazete)")
        status_log.append(f"- Resmî Gazete: {len(items)} madde")
        return items
    except Exception as exc:
        log(f"Resmî Gazete hatası: {exc}")
        status_log.append(f"- Resmî Gazete: HATA ({exc})")
        return []


def fetch_ogm_rss(default_date: str, status_log: list[str]) -> list[dict]:
    log("OGM RSS okunuyor...")
    url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        items = extract_rss_items(raw, "OGM Duyurular", limit=15, default_date=default_date)
        log(f"{len(items)} madde alındı (OGM RSS)")
        status_log.append(f"- OGM RSS: {len(items)} madde")
        return items
    except Exception as exc:
        log(f"OGM RSS hatası: {exc}")
        status_log.append(f"- OGM RSS: HATA ({exc})")
        return []


def fetch_google_news(interests: list[str], default_date: str, status_log: list[str]) -> list[dict]:
    log("Google Haberler RSS okunuyor...")
    all_items: list[dict] = []
    for interest in interests:
        query = urllib.parse.quote_plus(f"{interest} when:1d")
        url = f"https://news.google.com/rss/search?q={query}&hl=tr&gl=TR&ceid=TR:tr"
        try:
            raw = fetch_bytes(url, timeout=30, retries=2)
            items = extract_rss_items(raw, "Google Haberler", limit=5, default_date=default_date)
            all_items.extend(items)
            status_log.append(f"- Google Haberler ({interest}): {len(items)} madde")
        except Exception as exc:
            log(f"Google Haberler hatası ({interest}): {exc}")
            status_log.append(f"- Google Haberler ({interest}): HATA ({exc})")
    log(f"{len(all_items)} madde alındı (Google Haberler)")
    return all_items


def fetch_extra_rss(feeds: list[str], default_date: str, status_log: list[str]) -> list[dict]:
    if not feeds:
        status_log.append("- Ek RSS kaynakları: yok / atlandı")
        return []
    log("Ek RSS kaynakları okunuyor...")
    all_items: list[dict] = []
    for feed_url in feeds:
        try:
            raw = fetch_bytes(feed_url, timeout=30, retries=2)
            host = urllib.parse.urlparse(feed_url).netloc or feed_url
            items = extract_rss_items(raw, host, limit=10, default_date=default_date)
            all_items.extend(items)
            status_log.append(f"- Ek RSS ({host}): {len(items)} madde")
        except Exception as exc:
            log(f"Ek RSS hatası ({feed_url}): {exc}")
            status_log.append(f"- Ek RSS ({feed_url}): HATA ({exc})")
    log(f"{len(all_items)} madde alındı (Ek RSS)")
    return all_items


def get_seen_urls(repo: str, token: str) -> set[str]:
    if not repo or not token:
        return set()
    log("Önceki bülten bağlantıları kontrol ediliyor...")
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = fetch_bytes(url, timeout=30, retries=2, headers=headers)
        issues = json.loads(raw.decode("utf-8"))
        seen: set[str] = set()
        url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        for issue in issues:
            body = issue.get("body") or ""
            for match in url_pattern.findall(body):
                seen.add(match.rstrip(".,;"))
        return seen
    except Exception as exc:
        log(f"Önceki issue'lar okunamadı: {exc}")
        return set()


def call_gemini_once(model: str, api_key: str, prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }

    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates döndü")
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p).strip()
            if not text:
                raise RuntimeError("Boş metin döndü")
            return text
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {exc.code}: {body}")
            if exc.code in {429, 500, 502, 503, 504} and attempt < 2:
                time.sleep(20)
            else:
                break
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(20)
            else:
                break
    raise RuntimeError(str(last_err))


def call_gemini_with_fallback(
    api_key: str,
    primary_model: str,
    fallback_model: str,
    prompt: str,
) -> tuple[str, str]:
    try:
        text = call_gemini_once(primary_model, api_key, prompt)
        return text, primary_model
    except Exception as primary_err:
        log(f"Birincil model ({primary_model}) başarısız: {primary_err}. Yedek model deneniyor...")
        try:
            text = call_gemini_once(fallback_model, api_key, prompt)
            return text, f"{fallback_model} (yedek)"
        except Exception as fallback_err:
            raise RuntimeError(
                f"Birincil ({primary_model}): {primary_err} | Yedek ({fallback_model}): {fallback_err}"
            )


def extract_json_array(text: str) -> list[dict]:
    start = text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadı")
    depth = 0
    in_str = False
    escape = False
    end = -1
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
    if end == -1:
        raise ValueError("JSON dizisi kapanmadı")
    parsed = json.loads(text[start:end])
    if not isinstance(parsed, list):
        raise ValueError("JSON kök yapısı liste değil")
    return parsed


def fetch_article_text(url: str, fallback_summary: str) -> str:
    is_eskiler = "/eskiler/" in url
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        text = decode_html(raw, force_windows_1254=is_eskiler)
        extractor = TextExtractor()
        extractor.feed(text)
        extracted = extractor.get_text()[:MAX_ARTICLE_TEXT_CHARS]
        if extracted:
            return extracted
    except Exception:
        pass
    return fallback_summary


def create_github_issue(repo: str, token: str, owner: str, title: str, body: str) -> str:
    url = f"https://api.github.com/repos/{repo}/issues"
    payload_dict = {"title": title, "body": body}
    if owner:
        payload_dict["assignees"] = [owner]
    payload = json.dumps(payload_dict).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("html_url", "")


def markdown_to_simple_html(md_text: str) -> str:
    lines = md_text.splitlines()
    html_lines: list[str] = ["<html><body>"]
    for line in lines:
        s = line.strip()
        if not s:
            html_lines.append("<br>")
            continue
        s_esc = html.escape(s)
        s_esc = re.sub(
            r"\[([^\]]+)\]\((https?://[^\s\)]+)\)",
            r'<a href="\2">\1</a>',
            s_esc,
        )
        s_esc = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s_esc)
        if s.startswith("### "):
            heading = html.escape(s[4:])
            html_lines.append(f"<h3>{heading}</h3>")
        elif s.startswith("- "):
            html_lines.append(f"<p>&bull; {s_esc[2:]}</p>")
        else:
            html_lines.append(f"<p>{s_esc}</p>")
    html_lines.append("</body></html>")
    return "\n".join(html_lines)


def send_email_if_configured(title: str, body: str, issue_url: str) -> None:
    gmail_addr = os.environ.get("GMAIL_ADDRESS", "").strip()
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not gmail_addr or not gmail_pass:
        log("E-posta bilgileri eksik, e-posta adımı atlandı.")
        return
    log("E-posta gönderiliyor...")
    try:
        full_plain = body
        if issue_url:
            full_plain = f"{body}\n\nGitHub Issue: {issue_url}"
        full_html_src = full_plain
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = gmail_addr
        msg["To"] = gmail_addr
        msg.set_content(full_plain)
        msg.add_alternative(markdown_to_simple_html(full_html_src), subtype="html")

        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_addr, gmail_pass)
            server.send_message(msg)
        log("E-posta gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def main() -> None:
    now_tr = get_turkey_now()
    date_iso = now_tr.strftime("%Y-%m-%d")
    date_tr = now_tr.strftime("%d.%m.%Y")
    issue_title = f"Günlük bülten - {date_tr}"

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    fallback_model = (
        os.environ.get("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL).strip() or DEFAULT_FALLBACK_MODEL
    )

    log("İlgi alanları okunuyor...")
    interests = read_lines_file("ilgi_alanlari.txt")
    extra_feeds = read_lines_file("kaynaklar.txt")

    status_log: list[str] = []
    raw_items: list[dict] = []
    raw_items.extend(fetch_resmi_gazete(date_iso, status_log))
    raw_items.extend(fetch_ogm_rss(date_iso, status_log))
    raw_items.extend(fetch_google_news(interests, date_iso, status_log))
    raw_items.extend(fetch_extra_rss(extra_feeds, date_iso, status_log))

    seen_urls = get_seen_urls(repo, token)
    deduped: list[dict] = []
    seen_in_run: set[str] = set()
    for item in raw_items:
        url = item["url"].rstrip(".,;")
        if url in seen_in_run or url in seen_urls:
            continue
        seen_in_run.add(url)
        deduped.append(item)
        if len(deduped) >= MAX_ITEMS:
            break

    log(f"Tekrarlar ayıklandıktan sonra {len(deduped)} madde kaldı.")

    status_block = "\n## Kaynak durumu\n" + "\n".join(status_log)

    if not deduped:
        body = f"Bugün yeni madde bulunamadı.{status_block}"
        issue_url = create_github_issue(repo, token, owner, issue_title, body) if repo and token else ""
        send_email_if_configured(issue_title, body, issue_url)
        return

    if not api_key:
        plain_list = "\n".join(f"- {it['title']} ({it['source']}) - {it['url']}" for it in deduped[:20])
        body = f"Hata: GEMINI_API_KEY tanımlı değil.\n{status_block}\n\n## Toplanan başlıklar\n{plain_list}"
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body) if repo and token else ""
        send_email_if_configured("Gemini'ye ulaşılamadı", body, issue_url)
        return

    indexed_items = [
        {
            "numara": idx + 1,
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "kisa_aciklama": it["summary"],
        }
        for idx, it in enumerate(deduped)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanlarına göre maddeleri seç.\n"
        "Her ilgi alanı için en ilgili en fazla 3 madde seç; toplamda en fazla 10 madde seç.\n"
        "Yalnızca listedeki 'numara' değerlerini kullan, madde uydurma.\n"
        "Yanıtı YALNIZCA şu JSON formatında ver:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(indexed_items, ensure_ascii=False)}"
    )

    log("Gemini seçim yapıyor...")
    try:
        sel_text, sel_model = call_gemini_with_fallback(api_key, primary_model, fallback_model, selection_prompt)
        selections = extract_json_array(sel_text)
    except Exception as exc:
        log(f"Seçim aşamasında Gemini hatası: {exc}")
        plain_list = "\n".join(f"- {it['title']} ({it['source']}) - {it['url']}" for it in deduped[:20])
        body = (
            f"Hata: {exc}\n"
            f"Model denemeleri: {primary_model} / {fallback_model}\n"
            f"{status_block}\n\n"
            f"## Toplanan başlıklar\n{plain_list}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body) if repo and token else ""
        send_email_if_configured("Gemini'ye ulaşılamadı", body, issue_url)
        return

    time.sleep(5)

    valid_groups: list[dict] = []
    used_nums: set[int] = set()
    for entry in selections:
        if not isinstance(entry, dict):
            continue
        interest_name = str(entry.get("ilgi_alani", "")).strip()
        nums = entry.get("maddeler") or []
        chosen_articles: list[dict] = []
        for n in nums:
            if not isinstance(n, int):
                continue
            if n < 1 or n > len(deduped) or n in used_nums:
                continue
            if len(chosen_articles) >= 3 or len(used_nums) >= 10:
                break
            used_nums.add(n)
            src_item = deduped[n - 1]
            log(f"İçerik getiriliyor: {src_item['title'][:60]}...")
            article_text = fetch_article_text(src_item["url"], src_item["summary"])
            chosen_articles.append(
                {
                    "baslik": src_item["title"],
                    "baglanti": src_item["url"],
                    "kaynak": src_item["source"],
                    "tarih": src_item["date"],
                    "metin": article_text,
                }
            )
        valid_groups.append({"ilgi_alani": interest_name, "maddeler": chosen_articles})

    if not used_nums:
        body = f"Bugün seçilecek yeni madde bulunamadı.{status_block}"
        issue_url = create_github_issue(repo, token, owner, issue_title, body) if repo and token else ""
        send_email_if_configured(issue_title, body, issue_url)
        return

    summary_prompt = (
        "Aşağıdaki seçili maddelere dayanarak Türkçe bir günlük bülten (Markdown) yaz.\n"
        "Kurallar:\n"
        "- Yalnızca verilen metinlere dayan, bilgi uydurma.\n"
        "- Başlıkları ve bağlantıları aynen koru.\n"
        "- Yabancı dildeki haberleri Türkçe özetle.\n"
        "- Her ilgi alanı için bir ara başlık kullan: ### <İlgi alanı>\n"
        "- İçeriği olmayan ilgi alanı için tam olarak 'Bugün yeni bir şey yok.' yaz.\n"
        "- Her maddeyi şu biçimde yaz:\n"
        "  - **[Başlık](bağlantı)** [Kaynak adı] · tarih\n"
        "    2-3 cümlelik Türkçe özet; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n\n"
        f"Veri:\n{json.dumps(valid_groups, ensure_ascii=False)}"
    )

    log("Gemini özet hazırlıyor...")
    try:
        bulletin, sum_model = call_gemini_with_fallback(api_key, primary_model, fallback_model, summary_prompt)
    except Exception as exc:
        log(f"Özet aşamasında Gemini hatası: {exc}")
        plain_list = "\n".join(f"- {it['title']} ({it['source']}) - {it['url']}" for it in deduped[:20])
        body = (
            f"Hata: {exc}\n"
            f"Seçim modeli: {sel_model}\n"
            f"{status_block}\n\n"
            f"## Toplanan başlıklar\n{plain_list}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body) if repo and token else ""
        send_email_if_configured("Gemini'ye ulaşılamadı", body, issue_url)
        return

    final_body = (
        f"{bulletin.strip()}\n"
        f"{status_block}\n"
        f"- Gemini modelleri: seçim={sel_model}, özet={sum_model}"
    )

    log("GitHub issue açılıyor...")
    issue_url = ""
    if repo and token:
        try:
            issue_url = create_github_issue(repo, token, owner, issue_title, final_body)
            log(f"Issue açıldı: {issue_url}")
        except Exception as exc:
            log(f"Issue açılamadı: {exc}")
    else:
        log("GITHUB_REPOSITORY veya GITHUB_TOKEN eksik, issue atlandı.")

    send_email_if_configured(issue_title, final_body, issue_url)


if __name__ == "__main__":
    main()
