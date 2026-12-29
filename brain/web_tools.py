import ipaddress
import socket
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from brain.config import MAX_WEB_BYTES, MAX_WEB_CHARS
from brain.security import wrap_untrusted

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS  # type: ignore

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
    ),
    "Accept-Language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
}


def validate_public_url(url: str) -> None:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("URL non valido: usa un indirizzo completo http:// o https://.")
    host = parsed.hostname
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ValueError(f"Impossibile risolvere il dominio '{host}': {e}") from e

    for info in infos:
        ip_obj = ipaddress.ip_address(info[4][0])
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            raise ValueError("Accesso negato: gli indirizzi di rete locale o privata non sono consentiti.")


def _safe_http_get(url: str, max_redirects: int = 5) -> requests.Response:
    current_url = url.strip()
    for _ in range(max_redirects + 1):
        validate_public_url(current_url)
        resp = requests.get(
            current_url,
            headers=_HEADERS,
            timeout=20,
            stream=True,
            allow_redirects=False,
        )
        if resp.is_redirect or resp.is_permanent_redirect:
            loc = resp.headers.get("Location")
            resp.close()
            if not loc:
                raise ValueError("Redirect HTTP privo di header Location.")
            current_url = urljoin(current_url, loc)
            continue
        return resp
    raise ValueError("Troppi redirect HTTP consecutivi.")


def web_search(query: str, max_results: int = 6, region: str = "it-it") -> str:
    """Cerca informazioni aggiornate su Internet per parole chiave (DuckDuckGo) e restituisce titoli, URL ed estratti."""
    clean_query = query.strip()
    if not clean_query:
        return "Inserisci una query di ricerca valida."

    limit = max(1, min(int(max_results), 10))
    try:
        raw_results = list(DDGS().text(clean_query, region=region, max_results=limit))
    except Exception as e:
        return f"Errore durante la ricerca web per '{clean_query}': {e}"

    if not raw_results:
        return f"Nessun risultato web trovato per '{clean_query}'."

    lines = [f"Risultati ricerca web per: {clean_query}\n"]
    for idx, item in enumerate(raw_results, start=1):
        title = (item.get("title") or "(Senza titolo)").strip()
        href = (item.get("href") or item.get("link") or "").strip()
        body = (item.get("body") or item.get("snippet") or "").strip()
        lines.append(f"{idx}. {title}\n   URL: {href}\n   Estratto: {body}")

    return wrap_untrusted("\n\n".join(lines))


def read_web_page(url: str) -> str:
    """Scarica ed estrae il testo principale di una pagina web pubblica dato il suo URL (http/https)."""
    clean_url = url.strip()
    resp = _safe_http_get(clean_url)
    try:
        resp.raise_for_status()
        ctype = resp.headers.get("Content-Type", "").lower()
        if "text/html" not in ctype and "text/plain" not in ctype and "application/xhtml" not in ctype:
            return f"Tipo di contenuto '{ctype}' non testuale; impossibile estrarre testo da {clean_url}."

        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=16384):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_WEB_BYTES:
                chunks.append(chunk[: max(0, MAX_WEB_BYTES - (total - len(chunk)))])
                break
            chunks.append(chunk)

        raw_html = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
    finally:
        resp.close()

    if "text/plain" in ctype:
        extracted = raw_html
        page_title = clean_url
    else:
        soup = BeautifulSoup(raw_html, "html.parser")
        page_title = soup.title.string.strip() if soup.title and soup.title.string else clean_url
        for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside", "form"]):
            tag.decompose()
        lines = [ln.strip() for ln in soup.get_text(separator="\n").splitlines() if ln.strip()]
        extracted = "\n".join(lines)

    if not extracted.strip():
        return f"Nessun testo leggibile estratto da {clean_url} (il sito potrebbe richiedere JavaScript o login)."

    if len(extracted) > MAX_WEB_CHARS:
        extracted = extracted[:MAX_WEB_CHARS] + f"\n\n[... testo troncato a {MAX_WEB_CHARS} caratteri ...]"

    return wrap_untrusted(f"URL: {clean_url}\nTitolo pagina: {page_title}\n\nContenuto estratto:\n{extracted}")
