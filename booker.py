#!/usr/bin/env python3
"""Автобронювання кортів (tenis4u.pl) + кнопки в Telegram.

Правила (config.json -> booking):
  - не більше одного корту на день (бот не бронює день, де вже є ваша бронь у tenis4u);
  - до гри >= auto_min_lead_hours (30 год) -> бронює сам і пише, до коли можна безкоштовно скасувати;
  - менше -> надсилає пропозицію з кнопками «Забронювати» / «Пропустити»;
  - тривалість: prefer_minutes (2 год), якщо блок дозволяє, інакше мінімальний блок (1.5 год);
  - якщо в день кілька варіантів -> найраніший час;
  - не більше max_active_auto активних автоброней одночасно.

Запуск:
  python booker.py poll SECONDS  - слухає кнопки Telegram SECONDS секунд (між перевірками в monitor.yml)
  python booker.py check         - перевірка входу і цін без бронювання (вручну)

Логін і пароль tenis4u беруться з секретів TENIS4U_LOGIN / TENIS4U_PASSWORD.
Дані про броні зберігаються лише в data/state.json (кеш Actions), не в репозиторії.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "state.json"
SEP = " · "
UA_DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
T4U_CLIENT = ("tenis", "secret")  # публічний OAuth-клієнт вебзастосунку tenis4u
MY_RESERVATIONS_URL = "https://app.tenis4u.pl/user/dashboard"


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def to_min(hhmm: str) -> int:
    h, m = str(hhmm).split(":")[:2]
    return int(h) * 60 + int(m)


def to_hm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def fmt_day(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{UA_DAYS[d.weekday()]} {d:%d.%m}"


# ---------------------------------------------------------------- Telegram

def tg(method: str, payload: dict, timeout: int = 30):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print(f"[telegram {method}] {json.dumps(payload, ensure_ascii=False)[:500]}")
        return None
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")).get("result")
    except urllib.error.HTTPError as exc:  # без URL: у ньому токен
        log(f"telegram {method}: HTTP {exc.code} {exc.read()[:200]!r}")
    except Exception as exc:  # noqa: BLE001
        log(f"telegram {method}: {type(exc).__name__}")
    return None


def tg_send(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int | None:
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    payload: dict = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [
            [{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
    res = tg("sendMessage", payload)
    return res.get("message_id") if isinstance(res, dict) else None


def tg_edit(message_id: int | None, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> None:
    if not message_id:
        tg_send(text, buttons)
        return
    payload: dict = {"chat_id": os.environ.get("TELEGRAM_CHAT_ID", "").strip(), "message_id": message_id,
                     "text": text, "disable_web_page_preview": True}
    payload["reply_markup"] = {"inline_keyboard": [
        [{"text": t, "callback_data": d} for t, d in row] for row in (buttons or [])]}
    tg("editMessageText", payload)


def tg_send_file(filename: str, content: bytes, caption: str = "") -> None:
    """Надсилає файл (sendDocument, multipart). Без токена лише друкує, що надіслав би."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        print(f"[telegram file {filename}, {len(content)} байт] {caption}")
        return
    boundary = "----padelmonitor" + str(int(time.time() * 1000))
    parts = []
    for name, value in (("chat_id", chat_id), ("caption", caption)):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                 f"Content-Type: text/calendar; charset=utf-8\r\n\r\n".encode() + content + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendDocument", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=30):
            pass
    except urllib.error.HTTPError as exc:  # без URL: у ньому токен
        log(f"telegram sendDocument: HTTP {exc.code}")
    except Exception as exc:  # noqa: BLE001
        log(f"telegram sendDocument: {type(exc).__name__}")


def ics_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def make_ics(item: dict, src: dict, tz: ZoneInfo, note: str = "") -> bytes:
    """Подія календаря для броні (час в UTC, нагадування за 2 год)."""
    start = datetime.fromisoformat(f"{item['day']}T{to_hm(item['start'])}").replace(tzinfo=tz)
    end = start + timedelta(minutes=item["end"] - item["start"])
    fmt = "%Y%m%dT%H%M%SZ"
    court = item["court"].split(SEP, 1)[-1]
    uid = cal_uid(item)
    desc = "\n".join(x for x in (note, my_url(src)) if x)
    title = f"Падел · {src.get('name', item['src'])} · {court}"
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//padel-monitor//UA", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{ics_escape(uid)}",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime(fmt)}",
        f"DTSTART:{start.astimezone(timezone.utc).strftime(fmt)}",
        f"DTEND:{end.astimezone(timezone.utc).strftime(fmt)}",
        f"SUMMARY:{ics_escape(title)}",
        f"LOCATION:{ics_escape(src.get('address') or src.get('name', ''))}",
        f"DESCRIPTION:{ics_escape(desc)}",
        "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Падел", "TRIGGER:-PT2H", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR", "",
    ]
    return "\r\n".join(lines).encode("utf-8")


def blonia_uid(day: str, start_min: int) -> str:
    """Одна стала подія календаря на гру в Błonia, хоч би звідки вона прийшла (бот, twojtenis, PTmates)."""
    return f"blonia-{day}-{start_min // 60:02d}{start_min % 60:02d}"


def cal_uid(item: dict) -> str:
    if "blonia" in _norm(item.get("src", "")) or "blonia" in _norm(item.get("court", "").split(SEP, 1)[0]):
        return f"{blonia_uid(item['day'], item['start'])}@padel-monitor"
    return f"{item.get('uuid') or item.get('key') or item['day']}@padel-monitor"


def send_calendar(item: dict, src: dict, tz: ZoneInfo, note: str = "") -> None:
    """Додає бронь у календар iCloud (якщо є секрети ICLOUD_*), інакше надсилає файл .ics у Telegram."""
    ics = make_ics(item, src, tz, note)
    item["cal_uid"] = cal_uid(item)
    try:
        import icloud_cal
        if icloud_cal.configured():
            icloud_cal.put_event(item["cal_uid"], ics)  # мовчки: пишемо в Telegram лише про помилки
            return
    except Exception as exc:  # noqa: BLE001 - календар не має ламати бронювання
        tg_send(f"⚠️ Не вдалося додати бронь у календар iCloud: {exc}")
    fname = f"padel-{item['day']}-{to_hm(item['start']).replace(':', '')}.ics"
    tg_send_file(fname, ics, "📅 Файл події для календаря")


def remove_calendar(item: dict) -> None:
    try:
        import icloud_cal
        if icloud_cal.configured():
            icloud_cal.delete_event(item.get("cal_uid") or cal_uid(item))
    except Exception as exc:  # noqa: BLE001
        tg_send(f"⚠️ Не вдалося прибрати подію з календаря iCloud: {exc}. Видаліть її вручну.")


# ---------------------------------------------------------------- tenis4u API

class T4UError(RuntimeError):
    pass


class Tenis4u:
    def __init__(self, src: dict):
        self.api = src.get("api_base", "https://api.tenis4u.pl").rstrip("/")
        self.header = src["client_header"]
        self.token: str | None = None

    def _req(self, method: str, path: str, body=None, form: str | None = None, auth: str | None = None):
        headers = {"X-Tenis-User-Agent": self.header, "Accept": "application/json",
                   "User-Agent": "padel-slot-monitor/1.0"}
        data = None
        if form is not None:
            data = form.encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = auth
        elif self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.api + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                err = json.loads(raw)
                msg = err.get("error") or err.get("message") or raw
                if isinstance(err.get("message"), str) and err.get("message") != msg:
                    msg = f"{msg}: {err['message']}"
            except json.JSONDecodeError:
                msg = raw[:200]
            raise T4UError(f"HTTP {exc.code} {method} {path.split('?')[0]}: {msg}") from None

    def login(self) -> None:
        user = os.environ.get("TENIS4U_LOGIN", "").strip()
        pw = os.environ.get("TENIS4U_PASSWORD", "")
        if not user or not pw:
            raise T4UError("немає секретів TENIS4U_LOGIN / TENIS4U_PASSWORD")
        basic = base64.b64encode(f"{T4U_CLIENT[0]}:{T4U_CLIENT[1]}".encode()).decode()
        form = "grant_type=password&username=" + urllib.parse.quote(user) + "&password=" + urllib.parse.quote(pw)
        res = self._req("POST", "/oauth/token", form=form, auth=f"Basic {basic}")
        self.token = res.get("access_token")
        if not self.token:
            raise T4UError("вхід не вдався (немає access_token)")

    def my_reservations(self) -> list[tuple[str, dict]]:
        """[(endpoint, бронь)] з обох списків броней tenis4u (нового v3 і старого)."""
        out: list[tuple[str, dict]] = []
        for path in ("/api/v3/reservations/my", "/reservation/list"):
            try:
                res = self._req("GET", path)
            except T4UError as exc:
                log(f"tenis4u {path}: {exc}")
                continue
            items = res if isinstance(res, list) else next(
                (v for v in (res or {}).values() if isinstance(v, list)), [])
            out += [(path, it) for it in items if isinstance(it, dict)]
        return out

    def my_days(self) -> set[str]:
        """Дні, на які у вас уже є активна бронь у tenis4u (будь-який клуб)."""
        days: set[str] = set()
        for _path, it in self.my_reservations():
            status = str(it.get("status") or it.get("reservation_status") or "").upper()
            if any(s in status for s in ("CANCEL", "DELETED", "REJECT")):
                continue
            for k in ("start_time", "starts_at", "startTime", "start_date", "date", "day"):
                v = it.get(k)
                if isinstance(v, str) and len(v) >= 10:
                    days.add(v[:10].replace("/", "-"))
                    break
        return days

    def tariff_id(self, station_id: int, start: datetime, end: datetime) -> tuple[int | None, float | None, list[str]]:
        q = urllib.parse.urlencode({
            "lightning": "false", "multisport": 0, "medicover": 0,
            "start": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "end": end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        })
        res = self._req("GET", f"/price/tariff/calculate/{station_id}?{q}")
        items = res.get("value", []) if isinstance(res, dict) and "value" in res else [res]
        items = [t for t in items if isinstance(t, dict) and t.get("id")]
        cash = [t for t in items if "CASH" in (t.get("available_payment_methods") or [])]
        best = (cash or items or [None])[0]
        return (best or {}).get("id"), (best or {}).get("cost"), list((best or {}).get("available_payment_methods") or [])

    def book(self, station_id: int, start: datetime, end: datetime) -> dict:
        tariff, cost, methods = self.tariff_id(station_id, start, end)
        if methods and "CASH" not in methods:
            raise T4UError("клуб приймає за цей час лише онлайн-оплату — не бронюю")
        body = {
            "station_id": int(station_id),
            "start_time": start.strftime("%Y-%m-%dT%H:%M:%S"),
            "end_time": end.strftime("%Y-%m-%dT%H:%M:%S"),
            "declared_player_count": 1,
            "payment_strategy": "ORGANIZER_PAYS",
            "lightning": False,
            "tariff_id": tariff,
        }
        if "CASH" in methods or not methods:
            # завжди явно обираємо готівку (як кнопка «Gotówka» в застосунку): без цього Padel House
            # ставить онлайн-оплату (скасування через 30 хв), а Fame лишає бронь «до оплати»
            body["payment"] = {"payment_method": "CASH",
                               "payment_config": {"return_url": "https://app.tenis4u.pl/user/dashboard"}}
        res = self._req("POST", "/api/v3/reservations", body=body)
        res = res if isinstance(res, dict) else {}
        pay = res.get("payment") if isinstance(res.get("payment"), dict) else {}
        if pay.get("redirect_url") or str(pay.get("payment_method") or pay.get("method") or "").upper() == "ONLINE":
            uuid = res.get("public_uuid") or res.get("uuid") or res.get("id")
            if uuid:
                try:
                    self.cancel(str(uuid))
                except T4UError as exc:
                    log(f"не вдалося скасувати онлайн-бронь {uuid}: {exc}")
            raise T4UError("клуб оформив бронь з онлайн-оплатою (сама скасувалась би за 30 хв) — скасував її")
        res["_cost"] = cost
        return res

    def pay_cash(self, uuid: str) -> dict:
        """Обрати оплату готівкою для вже створеної броні (як «Оплатити -> Gotówka» в застосунку)."""
        return self._req("POST", f"/api/v3/reservations/{uuid}/payments", body={
            "payment_method": "CASH",
            "payment_config": {"return_url": f"https://app.tenis4u.pl/reservation/{uuid}"}})

    def cancel(self, uuid: str) -> None:
        self._req("DELETE", f"/api/v3/reservations/{uuid}")


# ---------------------------------------------------------------- twojtenis.pl API

class Twojtenis:
    """Бронювання в клубі на twojtenis.pl. Вхід через невидимий браузер (tt_login.py)."""

    def __init__(self, src: dict):
        self.src = src
        self.api = src["api_base"].rstrip("/")            # .../api/v1
        self.club = src["club_id"]
        self.token: str | None = None
        self.svc: str | None = None                        # https://...tech-krakow...

    def _req(self, method: str, url: str, body=None):
        headers = {"Accept": "application/json", "User-Agent": "padel-slot-monitor/1.0"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                err = json.loads(raw)
                msg = err.get("error") or err.get("title") or err.get("message") or raw[:200]
                if isinstance(err, dict) and err.get("errors"):  # ASP.NET: {"errors": {"поле": ["причина"]}}
                    msg = f"{msg} {json.dumps(err['errors'], ensure_ascii=False)[:400]}"
                elif isinstance(err, dict) and err.get("detail"):
                    msg = f"{msg}: {err['detail']}"
                elif msg in ("Bad Request", "Conflict"):
                    msg = f"{msg} {raw[:300]}"
            except json.JSONDecodeError:
                msg = raw[:200]
            path = urllib.parse.urlparse(url).path
            raise T4UError(f"HTTP {exc.code} {method} {path}: {msg}") from None

    @staticmethod
    def _token_file() -> Path:
        # тимчасова папка запуску GitHub: поза репозиторієм, не комітиться, не потрапляє в кеш, зникає з запуском
        import tempfile
        return Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()) / "padel_tt_token.json"

    def login(self, fresh: bool = False) -> None:
        """Вхід займає ~20-30 с (браузер), тож токен (діє 24 год) тримаємо в тимчасовому файлі запуску.
        Перед опівніччю бот входить заздалегідь (tt-warm), щоб о 00:00 бронювати без затримки."""
        import tt_login
        path = self._token_file()
        cached = {}
        if not fresh and path.exists():
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cached = {}
        if cached.get("token") and cached.get("exp", 0) - time.time() > 3600:
            self.token = cached["token"]
        else:
            try:
                self.token, exp = tt_login.get_token()
            except tt_login.LoginError as exc:
                raise T4UError(f"вхід у twojtenis: {exc}") from None
            try:
                path.write_text(json.dumps({"token": self.token, "exp": exp or time.time() + 23 * 3600}),
                                encoding="utf-8")
                os.chmod(path, 0o600)
            except OSError:
                pass
        self.svc = self._req("GET", f"{self.api}/Clubs/{self.club}/technical-group")["serviceUrl"].rstrip("/")

    def my_bookings(self) -> list[dict]:
        today = date.today()
        q = urllib.parse.urlencode({"from": today.isoformat(), "to": (today + timedelta(days=40)).isoformat()})
        items = self._req("GET", f"{self.svc}/api/v1/bookings/my?{q}") or []
        def cancelled(b: dict) -> bool:
            if b.get("isDeleted") or b.get("isCancelled") or b.get("isCanceled") or b.get("cancelledAt"):
                return True
            return any(isinstance(v, str) and any(w in v.upper() for w in ("CANCEL", "DELETED", "REJECT"))
                       for k, v in b.items() if "status" in k.lower() or "state" in k.lower())
        return [b for b in items if isinstance(b, dict) and not cancelled(b)]

    def my_days(self) -> set[str]:
        return {str(b.get("date"))[:10] for b in self.my_bookings()}

    def book(self, location_id: str, location_name: str, day: str, start: str, end: str) -> dict:
        prof, price = self._prepare(location_id, day, start, end)
        body = self._body(prof, price, location_id, location_name, day, start, end)
        res = self._req("POST", f"{self.svc}/api/v1/Clubs/{self.club}/bookings", body)
        first = res[0] if isinstance(res, list) and res else res if isinstance(res, dict) else {}
        first["_cost"] = price["price"]
        return first

    def probe(self, location_id: str, location_name: str) -> str:
        """Діагностика: справжня ціна на майбутній день, але дата броні — вчора.
        Сервер спершу перевіряє формат полів; бронь у минулому створити неможливо."""
        future = (date.today() + timedelta(days=3)).isoformat()
        past = (date.today() - timedelta(days=1)).isoformat()
        prof, price = self._prepare(location_id, future, "21:00:00", "22:30:00")
        body = self._body(prof, price, location_id, location_name, past, "21:00:00", "22:30:00")
        nulls = [k for k, v in body.items() if v is None] + [f"requests.{k}" for k, v in body["requests"][0].items() if v is None]
        try:
            res = self._req("POST", f"{self.svc}/api/v1/Clubs/{self.club}/bookings", body)
            return f"НЕОЧІКУВАНО прийнято: {json.dumps(res, ensure_ascii=False)[:300]}"
        except T4UError as exc:
            return f"{exc} | порожні поля: {nulls or '-'}"

    def profile(self) -> dict:
        """Ваш профіль гравця в клубі (кешується, щоб опівночі не витрачати на нього час)."""
        if getattr(self, "_prof", None):
            return self._prof
        me = self._req("GET", f"{self.api}/Players/me")
        try:
            prof = self._req("GET", f"{self.api}/Clubs/{self.club}/players/{me['id']}")
        except T4UError as exc:
            if "HTTP 404" not in str(exc):
                raise
            prof = self._req("POST", f"{self.api}/Clubs/{self.club}/players/{me['id']}")
        self._prof = prof
        return prof

    def _prepare(self, location_id: str, day: str, start: str, end: str) -> tuple[dict, dict]:
        prof = self.profile()
        if prof.get("isBlocked"):
            raise T4UError("ваш профіль у клубі заблоковано")
        calc = self._req("POST", f"{self.api}/Clubs/{self.club}/actions/calculate-price", {
            "clubId": self.club, "locationId": location_id, "start": start, "end": end, "days": [day],
            "multiSportCardsUsed": 0, "medicoverCardsUsed": 0, "playerId": prof["id"],
            "isSmartTennisMatch": False, "isOnlinePayment": False})
        price = (calc.get("prices") or [{}])[0]
        if not price.get("checksum") or price.get("failed"):
            raise T4UError(f"клуб не дав ціну на цей час: {json.dumps(calc, ensure_ascii=False)[:200]}")
        return prof, price

    def _body(self, prof: dict, price: dict, location_id: str, location_name: str,
              day: str, start: str, end: str) -> dict:
        due = datetime.fromisoformat(f"{day}T{start}").replace(tzinfo=ZoneInfo("Europe/Warsaw"))
        return {
            "requests": [{
                "payment": {"amountToPay": price["price"], "discountType": "absolute", "discountValue": 0,
                            "paidAmount": 0, "initialAmount": price["price"],
                            "paymentDue": due.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                            "status": "awaiting", "isOnline": False},
                "locationId": location_id, "startHour": start, "endHour": end, "date": day,
                "price": price["price"], "checksum": price["checksum"], "locationName": location_name,
                "multiSportCardsUsed": price.get("multiSportCardsUsed", 0),
                "medicoverCardsUsed": price.get("medicoverCardsUsed", 0),
            }],
            "description": "", "bookerId": prof["id"],
            "bookerName": f"{prof.get('firstName', '')} {prof.get('lastName', '')}".strip(),
            # "comment" не передаємо: сервер чекає там об'єкт коментаря, а застосунок без коментаря поле пропускає
            "bookerType": 0, "clubName": self.src.get("name", ""),
            "bookerEmail": prof.get("email"), "bookerPhone": prof.get("phoneNumber"),
            "source": 0, "isSmartTennisMatch": False, "isOnlinePayment": False, "webApp": True,
        }

    def cancel(self, booking_id: str) -> None:
        self._req("POST", f"{self.svc}/api/v1/Bookings/my/{booking_id}/cancel", {})


def client_for(src: dict):
    return Twojtenis(src) if src.get("type") == "twojtenis" else Tenis4u(src)


CRED_ENV = {"tenis4u": "TENIS4U_LOGIN", "twojtenis": "TWOJTENIS_LOGIN"}


# ---------------------------------------------------------------- decisions

def bstate(state: dict) -> dict:
    b = state.setdefault("booking", {})
    b.setdefault("bookings", [])   # {id, day, start, end, court, src, uuid, auto, msg}
    b.setdefault("offers", {})     # id -> {day, start, end, court, src, msg, status}
    b.setdefault("skipped_days", [])
    b.setdefault("failed", [])     # ключі спроб, що не вдалися (не повторюємо)
    b.setdefault("seq", 0)
    return b


def next_id(b: dict) -> str:
    b["seq"] += 1
    return str(b["seq"])


def active_bookings(b: dict, now: datetime) -> list[dict]:
    return [x for x in b["bookings"] if x.get("status") == "active" and x["day"] >= now.date().isoformat()]


def my_url(src: dict) -> str:
    return src.get("booking_url", "") if src.get("type") in ("twojtenis", "ptmates") else MY_RESERVATIONS_URL


def segments_of(item: dict) -> list[dict]:
    """Частини гри: [{court, start, end}]. Стара бронь без segments - одна частина."""
    return item.get("segments") or [{"court": item["court"], "start": item["start"], "end": item["end"]}]


def free_by_club(state: dict, step: int) -> dict[tuple[str, str], dict[str, set[int]]]:
    """Вільні клітинки з останньої перевірки: (день, клуб) -> корт -> {хвилини початку}."""
    out: dict[tuple[str, str], dict[str, set[int]]] = {}
    for key in (state.get("free") or {}):
        try:
            day, hm, court = key.split("|", 2)
        except ValueError:
            continue
        src = court.split(SEP, 1)[0]
        out.setdefault((day, src), {}).setdefault(court, set()).add(int(hm[:2]) * 60 + int(hm[3:5]))
    return out


def plan_game(courts: dict[str, set[int]], day: str, cfg: dict, src_cfg: dict) -> dict | None:
    """Найраніша гра у ваш час: 2 год (інакше 1.5), можна по черзі на різних кортах одного клубу.
    Частини - щонайменше min_segment_minutes; у клубу з booking_unit_minutes=60 - цілі години;
    у клубу з no_30min_gap не лишаємо на корті «вікно» рівно 30 хв до чи після своєї частини."""
    alerts, bcfg = cfg["alerts"], cfg.get("booking") or {}
    if date.fromisoformat(day).weekday() not in alerts["weekdays"]:
        return None
    step = cfg["slot_minutes"]
    w_from, w_to = to_min(alerts["from"]), to_min(alerts["to"])
    unit = int(src_cfg.get("booking_unit_minutes", step))
    min_seg = int(bcfg.get("min_segment_minutes", 60))
    no_gap = bool(src_cfg.get("no_30min_gap"))
    durations = [bcfg.get("prefer_minutes", 120), bcfg.get("min_minutes", 90)]

    def run(court: str, s: int, e: int) -> tuple[int, int]:
        cells = courts[court]
        rs, re_ = s, e
        while rs - step in cells:
            rs -= step
        while re_ in cells:
            re_ += step
        return rs, re_

    def ok(court: str, s: int, e: int) -> bool:
        if e - s < min_seg or s % unit or e % unit:
            return False
        if any(t not in courts[court] for t in range(s, e, step)):
            return False
        if no_gap:
            rs, re_ = run(court, s, e)
            if s - rs == 30 or re_ - e == 30:
                return False
        return True

    def search(cur: int, end: int, depth: int, prev: str | None) -> list | None:
        if cur == end:
            return []
        if depth == 0:
            return None
        best = None
        for court in sorted(courts, key=lambda c: (c != prev, c)):
            if cur not in courts[court]:
                continue
            for length in range(end - cur, min_seg - 1, -unit):
                if not ok(court, cur, cur + length):
                    continue
                rest = search(cur + length, end, depth - 1, court)
                if rest is not None:
                    cand = [{"court": court, "start": cur, "end": cur + length}] + rest
                    if best is None or len(cand) < len(best):
                        best = cand
                    break
        return best

    for start in range(w_from, w_to, step):
        for dur in durations:
            if start + dur > w_to:
                continue
            segs = search(start, start + dur, int(bcfg.get("max_segments", 3)), None)
            if segs:
                return {"day": day, "start": start, "end": start + dur, "court": segs[0]["court"],
                        "segments": segs}
    return None


def court_text(item: dict) -> str:
    segs = segments_of(item)
    if len(segs) == 1:
        return segs[0]["court"].split(SEP, 1)[-1]
    return " → ".join(f"{s['court'].split(SEP, 1)[-1]} {to_hm(s['start'])}–{to_hm(s['end'])}" for s in segs)


def describe(item: dict, sources: dict) -> str:
    src = sources.get(item["src"], {})
    return (f"{src.get('name', item['src'])} · {court_text(item)}\n"
            f"{fmt_day(item['day'])} {to_hm(item['start'])}–{to_hm(item['end'])}")


def cancel_deadline(item: dict, tz: ZoneInfo, hours: int) -> datetime:
    start = datetime.fromisoformat(f"{item['day']}T{to_hm(item['start'])}").replace(tzinfo=tz)
    return start - timedelta(hours=hours)


def do_book(item: dict, sources: dict, court_ids: dict, tz: ZoneInfo, force: bool = False) -> tuple[bool, str]:
    """Повертає (успіх, текст). force: не відмовлятись, якщо на цей день у клубі вже є ваша бронь
    (заміна на клуб вищого пріоритету або гра, куди вас запросили)."""
    src = sources[item["src"]]
    segs = segments_of(item)
    if any(not court_ids.get(s["court"]) for s in segs):
        return False, "не знаю id корту (зачекайте наступної перевірки)"
    client = client_for(src)
    uuids: list[str] = []
    results: list[dict] = []
    try:
        client.login()
        try:
            my_days = client.my_days()
        except T4UError as exc:
            if "HTTP 401" not in str(exc) or not isinstance(client, Twojtenis):
                raise
            client.login(fresh=True)  # збережений токен уже не діє -> входимо заново
            my_days = client.my_days()
        if item["day"] in my_days and not force:
            return False, f"на цей день у вас уже є бронь у {src.get('name', item['src'])}"
        for s in segs:  # кожну частину гри бронюємо окремо
            station = court_ids[s["court"]]
            if isinstance(client, Twojtenis):
                res = client.book(station, s["court"].split(SEP, 1)[-1], item["day"],
                                  f"{to_hm(s['start'])}:00", f"{to_hm(s['end'] % (24 * 60))}:00")
            else:
                start = datetime.fromisoformat(f"{item['day']}T{to_hm(s['start'])}").replace(tzinfo=tz)
                res = client.book(station, start, start + timedelta(minutes=s["end"] - s["start"]))
            uuid = res.get("public_uuid") or res.get("uuid") or res.get("id")
            if not uuid:
                raise T4UError(f"незрозуміла відповідь сервера: {json.dumps(res, ensure_ascii=False)[:300]}")
            uuids.append(str(uuid))
            results.append(res)
    except T4UError as exc:
        for u in uuids:  # частину вже забронювали, а решту ні -> скасовуємо, щоб не лишилось пів гри
            try:
                client.cancel(u)
            except T4UError as exc2:
                log(f"не вдалося скасувати частину {u}: {exc2}")
        part = f" (частину {len(uuids) + 1} з {len(segs)}; уже заброньоване скасовано)" if uuids else ""
        return False, f"{exc}{part}"
    item["uuid"] = uuids[0]
    item["uuids"] = uuids
    costs = [r.get("_cost") for r in results if r.get("_cost") is not None]
    item["cost"] = sum(float(c) for c in costs) if costs else None
    item["status"] = "active"
    until = sorted(str(r["cancelUntil"]) for r in results if r.get("cancelUntil"))
    if until:
        item["cancel_until"] = until[0]
    extra = ""
    bad = [str(r.get("status")) for r in results
           if r.get("status") and str(r.get("status")).upper() not in ("CONFIRMED", "ACTIVE", "CREATED")]
    if bad:
        extra = f"\nСтатус бронювання: {', '.join(bad)} — перевірте в застосунку."
    return True, extra


def taken_first(reason: str) -> bool:
    """Клуб відмовив, бо цей час уже хтось забронював (ми не встигли)."""
    r = str(reason).upper()
    return any(s in r for s in ("ALREADYBOOKED", "ALREADY_BOOKED", "HOUR_OCCUPIED", "OCCUPIED"))


def needs_cash(it: dict) -> bool:
    """Бронь tenis4u, де ви організатор і спосіб оплати ще не обрано (статус PENDING_PAYMENT / оплата NONE)."""
    pay = str(it.get("my_payment_status") or "").upper()
    status = str(it.get("status") or "").upper()
    role = str(it.get("my_role") or "ORGANIZER").upper()
    return role == "ORGANIZER" and (pay in ("", "NONE", "UNPAID", "PENDING_PAYMENT") and
                                    (status == "PENDING_PAYMENT" or pay in ("UNPAID", "PENDING_PAYMENT")))


def verify_bookings(b: dict, sources: dict, now: datetime, state: dict | None = None) -> None:
    """Раз на годину звіряє броні: скасовані (клубом чи вами) броні бота знімає, щоб день знову можна було
    бронювати; будь-яку скасовану бронь прибирає з календаря (а гру Błonia - і з PTmates)."""
    if time.time() - b.get("verified_at", 0) < 3600:
        return
    b["verified_at"] = time.time()
    active = active_bookings(b, now)
    gone: list[dict] = []
    tt_mine = [x for x in active if (sources.get(x["src"]) or {}).get("type") == "twojtenis"]
    tt_gone = [x for x in b["bookings"] if x.get("status") == "gone" and x["day"] >= now.date().isoformat()
               and (sources.get(x["src"]) or {}).get("type") == "twojtenis"]
    if (tt_mine or tt_gone) and os.environ.get("TWOJTENIS_LOGIN"):
        try:
            tc = Twojtenis(sources[(tt_mine or tt_gone)[0]["src"]])
            tc.login()
            try:
                items = tc.my_bookings()
            except T4UError as exc:
                if "HTTP 401" not in str(exc):
                    raise
                tc.login(fresh=True)
                items = tc.my_bookings()
            alive_tt = {str(it.get("id")) for it in items}

            def tt_alive(x: dict) -> bool:
                # id з відповіді на бронь і id у «моїх бронях» можуть різнитись -> звіряємо ще й день і час
                if all(str(u) in alive_tt for u in (x.get("uuids") or [x["uuid"]])):
                    return True
                for s in segments_of(x):
                    if not any(str(it.get("date"))[:10] == x["day"]
                               and to_min(str(it.get("startTime") or "00:00")[:5]) < s["end"]
                               and (to_min(str(it.get("endTime") or "00:00")[:5]) or 24 * 60) > s["start"]
                               for it in items):
                        return False
                return True
            if items:  # порожній список при наявних бронях бота - підозріло, нічого не знімаємо
                gone += [x for x in tt_mine if not tt_alive(x)]
            # броні, які раніше помилково вважались скасованими, а насправді активні -> повертаємо
            for x in tt_gone:
                if tt_alive(x):
                    x["status"] = "active"
                    if x["day"] in b.get("skipped_days", []):
                        b["skipped_days"].remove(x["day"])
                    if state is not None:
                        ((state.get("ptmates") or {}).get("dead_blonia") or {}).pop(
                            f"{x['day']}T{to_hm(x['start'])}", None)
                    send_calendar(x, sources[x["src"]], now.tzinfo)
                    tg_send(f"↩️ Помилка звірки: бронь насправді активна, повернув її в календар:\n"
                            f"{describe(x, sources)}")
        except T4UError as exc:
            log(f"verify/twojtenis: {exc}")
    t4u_src = next((s for s in sources.values() if s.get("type") == "tenis4u" and s.get("enabled", True)), None)
    mine = [x for x in active if (sources.get(x["src"]) or {}).get("type") == "tenis4u"]
    if not t4u_src or not os.environ.get("TENIS4U_LOGIN"):
        mine = []
    try:
        if not t4u_src or not os.environ.get("TENIS4U_LOGIN"):
            raise T4UError("немає секретів tenis4u")
        client = Tenis4u(t4u_src)
        client.login()
        alive = set()
        unpaid = set()
        removed = b.setdefault("cal_removed", {})  # uuid скасованих броней, уже прибраних з календаря -> день
        today = now.date().isoformat()
        for k in [k for k, d in removed.items() if d < today]:
            removed.pop(k)
        for _p, it in client.my_reservations():
            status = str(it.get("status") or "").upper()
            uid = str(it.get("public_uuid") or it.get("uuid") or it.get("id"))
            if not any(s in status for s in ("CANCEL", "DELETED", "REJECT", "EXPIRED")):
                alive.add(uid)
                if needs_cash(it):
                    unpaid.add(uid)
                continue
            # скасована бронь (зокрема ваша власна) -> її подію в календарі прибираємо один раз
            day = str(it.get("start_time") or it.get("date") or "")[:10].replace("/", "-")
            if day >= today and uid not in removed and uid not in {str(x.get("uuid")) for x in mine}:
                remove_calendar({"cal_uid": f"{uid}@padel-monitor"})
                removed[uid] = day
                log(f"verify: скасована бронь tenis4u {day} - подію прибрано з календаря")
        for x in mine:  # броні бота «до оплати» -> оплата готівкою
            for u in x.get("uuids") or [x.get("uuid")]:
                if u not in unpaid:
                    continue
                try:
                    res = client.pay_cash(u)
                    if isinstance(res, dict) and (res.get("payment") or {}).get("redirect_url"):
                        log(f"pay_cash {u}: клуб повернув онлайн-оплату")
                    else:
                        log(f"pay_cash {u}: готівка")
                except T4UError as exc:
                    log(f"pay_cash {u}: {exc}")
        gone += [x for x in mine if x.get("uuid") and any(u not in alive for u in (x.get("uuids") or [x["uuid"]]))]
    except T4UError as exc:
        log(f"verify: {exc}")
    for x in gone:
        x["status"] = "gone"
        if x["day"] not in b["skipped_days"]:
            b["skipped_days"].append(x["day"])  # скасували в застосунку клубу -> цей день більше не бронюємо
        forget_game(state, x)
        pt = "; з PTmates приберу протягом 30 хв" if "blonia" in _norm(x.get("src", "")) else ""
        tg_send(f"ℹ️ Бронь більше не активна (скасована клубом або вами), прибрав з календаря{pt}. Цей день більше не бронюю сам:\n"
                f"{describe(x, sources)}")


def cancel_text(item: dict, tz: ZoneInfo, hours: int) -> str:
    """«Скасувати безкоштовно можна до …» — з відповіді клубу (twojtenis) або за налаштуванням."""
    dl = free_cancel_until(item, tz, hours)
    return f"Скасувати безкоштовно можна до {fmt_day(dl.date().isoformat())} {dl:%H:%M}."


def club_rank(cfg: dict, src: str) -> int:
    """Пріоритет клубу: 0 - найвищий (booking.priority у config.json); клуби поза списком - найнижчі."""
    pr = (cfg.get("booking") or {}).get("priority") or []
    return pr.index(src) if src in pr else len(pr)


def day_games(state: dict, b: dict, now: datetime) -> tuple[dict, set, dict]:
    """Що вже є у ваші дні: (день -> активна бронь бота, дні з вашими власними іграми не від бота,
    день -> хто бронював гру, де ви учасник). Ігри беруться з PTmates (оновлюються раз на 30 хв)."""
    today = now.date().isoformat()
    bot = {x["day"]: x for x in active_bookings(b, now)}
    own: set[str] = set()
    other: dict[str, str] = {}
    for g in (state.get("ptmates") or {}).get("games") or []:
        d = g.get("day", "")
        if d < today or d in bot:
            continue
        if g.get("mine"):
            own.add(d)
        else:
            other.setdefault(d, g.get("owner") or "хтось інший")
    for d in own:
        other.pop(d, None)
    return bot, own, other


def forget_game(state: dict | None, item: dict) -> None:
    """Бронь скасовано: прибрати з календаря, а гру Błonia - і з PTmates (на наступній синхронізації)."""
    remove_calendar(item)
    if state is not None and "blonia" in _norm(item.get("src", "")):
        dead = state.setdefault("ptmates", {"hash": {}}).setdefault("dead_blonia", {})
        dead[f"{item['day']}T{to_hm(item['start'])}"] = item["day"]


def cancel_replaced(old: dict, b: dict, sources: dict, state: dict | None) -> str:
    """Скасовує бронь нижчого пріоритету після вдалої броні вищого. Повертає рядок для повідомлення."""
    src = sources.get(old["src"]) or {}
    try:
        client = client_for(src)
        client.login()
        for u in old.get("uuids") or [old["uuid"]]:
            client.cancel(u)
    except T4UError as exc:
        return (f"\n⚠️ Попередню бронь скасувати не вдалося ({exc}), скасуйте її вручну:\n"
                f"{describe(old, sources)}\n{my_url(src)}")
    old["status"] = "replaced"
    tg_edit(old.get("msg"), "🔄 Замінено на клуб вищого пріоритету, бронь скасовано:\n" + describe(old, sources))
    forget_game(state, old)
    return f"\n🔄 Замість попередньої броні (скасовано):\n{describe(old, sources)}"


def free_cancel_until(item: dict, tz: ZoneInfo, hours: int) -> datetime:
    dl = None
    if item.get("cancel_until"):
        try:
            dl = datetime.fromisoformat(item["cancel_until"].replace("Z", "+00:00"))
            dl = dl.replace(tzinfo=tz) if dl.tzinfo is None else dl.astimezone(tz)
        except ValueError:
            dl = None
    return dl or cancel_deadline(item, tz, hours)


def announce_booked(item: dict, b: dict, sources: dict, tz: ZoneInfo, cancel_h: int, extra: str = "") -> None:
    """Автобронь вдалася: запам'ятати, повідомити з кнопкою скасування, додати в календар."""
    b["bookings"].append(item)
    cost = f"\nЦіна: {item['cost']:g} zł (оплата в клубі)" if item.get("cost") else ""
    item["msg"] = tg_send(
        f"✅ Забронював корт\n{describe(item, sources)}{cost}\n"
        f"{cancel_text(item, tz, cancel_h)}{extra}\n"
        f"{my_url(sources[item['src']])}",
        [[("❌ Скасувати бронь", f"c:{item['id']}")]])
    send_calendar(item, sources[item["src"]], tz, f"{cost.strip()}\n{cancel_text(item, tz, cancel_h)}")


def midnight_rush(now: datetime) -> bool:
    return (now.hour == 23 and now.minute >= 55) or (now.hour == 0 and now.minute < 5)


# ---------------------------------------------------------------- «постріл» опівночі (Błonia)
# Опівночі новий день у Błonia розбирають за секунди. Тому о 23:58 бот уже бачить розклад нового дня
# (там стоять лише постійні броні клубу), заздалегідь обирає гру і входить, а рівно о 00:00:00 одразу
# надсилає бронь (ціна + бронь), повторюючи щосекунди, поки день не відкриється.

def _plan_file() -> Path:
    import tempfile
    return Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()) / "padel_midnight_plan.json"


def midnight_prepare() -> int:
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["timezone"])
    now = datetime.now(tz)
    bcfg = cfg.get("booking") or {}
    path = _plan_file()
    path.unlink(missing_ok=True)
    src = next((s for s in cfg["sources"] if s.get("type") == "twojtenis" and s.get("enabled", True)
                and s["short"] in bcfg.get("sources", [])), None)
    if not bcfg.get("enabled") or not src or not os.environ.get("TWOJTENIS_LOGIN"):
        return 0
    day = ((now + timedelta(minutes=10)).date() + timedelta(days=int(src.get("days_ahead", 7)))).isoformat()
    state = load_state()
    b = bstate(state)
    bot, own, other = day_games(state, b, now)
    cur = bot.get(day)
    if day in b["skipped_days"] or day in own or day in other:
        print(f"опівнічний план: {day} пропущено або у вас уже є гра (тоді лише пропозиція кнопкою)")
        return 0
    if cur and club_rank(cfg, cur["src"]) <= club_rank(cfg, src["short"]):
        print(f"опівнічний план: {day} уже заброньовано")
        return 0
    client = Twojtenis(src)
    try:
        client.login(fresh=True)
        prof = client.profile()
    except T4UError as exc:
        print(f"опівнічний план: вхід не вдався: {exc}")
        return 1
    import collector  # той самий розрахунок вільних клітинок, що й у звичайній перевірці
    day_start = datetime.fromisoformat(f"{day}T00:00").replace(tzinfo=tz)
    try:
        res = collector.collect_twojtenis(dict(src, days_ahead=0), cfg, tz, day_start)
    except Exception as exc:  # noqa: BLE001
        print(f"опівнічний план: розклад {day} недоступний: {exc}")
        return 1
    courts: dict[str, set[int]] = {}
    for key in res["free"]:
        d, hm, court = key.split("|", 2)
        if d == day:
            courts.setdefault(court, set()).add(to_min(hm))
    plan = plan_game(courts, day, cfg, src)
    if not plan:
        print(f"опівнічний план: на {day} у ваш час немає гри від {bcfg.get('min_minutes', 90)} хв")
        return 0
    plan.update(src=src["short"],
                key=f"{day}|{plan['start']}|" + "+".join(s["court"] for s in plan["segments"]))
    if cur:  # на цей день є бронь у клубі нижчого пріоритету - після успіху її скасуємо
        plan["replaces"] = cur["id"]
    stations = {s["court"]: res["court_ids"][s["court"]] for s in plan["segments"]}
    path.write_text(json.dumps({"plan": plan, "stations": stations, "prof": prof}, ensure_ascii=False),
                    encoding="utf-8")
    print(f"опівнічний план: {day} {to_hm(plan['start'])}–{to_hm(plan['end'])} {court_text(plan)}")
    return 0


def _too_early(reason: str) -> bool:
    r = str(reason).upper()
    return "TOOFAR" in r or "TOO_FAR" in r or "НЕ ДАВ ЦІНУ" in r


def midnight_fire() -> int:
    path = _plan_file()
    if not path.exists():
        return 0
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.unlink(missing_ok=True)  # одна спроба на ніч; далі працює звичайна перевірка
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["timezone"])
    sources = {s["short"]: s for s in cfg["sources"]}
    item = saved["plan"]
    src = sources[item["src"]]
    client = Twojtenis(src)
    client.login()
    client._prof = saved.get("prof")
    deadline = time.time() + 20
    uuids: list[str] = []
    results: list[dict] = []
    error = ""
    for s in segments_of(item):
        while True:
            try:
                res = client.book(saved["stations"][s["court"]], s["court"].split(SEP, 1)[-1], item["day"],
                                  f"{to_hm(s['start'])}:00", f"{to_hm(s['end'] % (24 * 60))}:00")
                uuid = res.get("id") or res.get("uuid")
                if not uuid:
                    raise T4UError(f"незрозуміла відповідь: {json.dumps(res, ensure_ascii=False)[:200]}")
                uuids.append(str(uuid))
                results.append(res)
                break
            except T4UError as exc:
                if _too_early(str(exc)) and time.time() < deadline:
                    time.sleep(1)  # день ще не відкрився - пробуємо знову
                    continue
                error = str(exc)
                break
        if error:
            break
    state = load_state()
    b = bstate(state)
    now = datetime.now(tz)
    if error:
        for u in uuids:
            try:
                client.cancel(u)
            except T4UError:
                pass
        print(f"опівнічна бронь не вдалася о {now:%H:%M:%S}: {error}")
        b["failed"].append(item["key"])
        save_state(state)
        return 1  # звичайна перевірка одразу після цього пошукає інший варіант
    item.update(id=next_id(b), auto=True, status="active", uuid=uuids[0], uuids=uuids)
    costs = [r.get("_cost") for r in results if r.get("_cost") is not None]
    item["cost"] = sum(float(c) for c in costs) if costs else None
    until = sorted(str(r["cancelUntil"]) for r in results if r.get("cancelUntil"))
    if until:
        item["cancel_until"] = until[0]
    extra = ""
    old = next((x for x in active_bookings(b, now) if x.get("id") == item.get("replaces")), None)
    if old:
        extra = cancel_replaced(old, b, sources, state)
    announce_booked(item, b, sources, tz, (cfg.get("booking") or {}).get("cancel_limit_hours", 24), extra)
    save_state(state)
    print(f"опівнічна бронь OK о {now:%H:%M:%S}: {item['day']} {to_hm(item['start'])}–{to_hm(item['end'])}")
    return 0


def process(blocks: list[dict], cfg: dict, state: dict, now: datetime, tz: ZoneInfo,
            sources: dict, court_ids: dict) -> set[str]:
    """Викликається з collector.py після кожної перевірки. Повертає дні, про які не треба
    надсилати звичайні сповіщення (там уже є бронь або пропозиція)."""
    bcfg = cfg.get("booking") or {}
    if not bcfg.get("enabled"):
        return set()
    b = bstate(state)
    allowed = set()
    for short in bcfg.get("sources", []):
        env = CRED_ENV.get((sources.get(short) or {}).get("type", ""), "")
        if env and os.environ.get(env):
            allowed.add(short)
        elif env and not b.get(f"warned_{env}"):
            b[f"warned_{env}"] = True
            tg_send(f"⚠️ Автобронювання для {short} увімкнене, але немає секрету {env} у GitHub.")
    if not allowed:
        return set()

    today = now.date().isoformat()
    if not os.environ.get("PADEL_SELFTEST") and not midnight_rush(now):  # опівночі - не гаємо часу
        verify_bookings(b, sources, now, state)
    # прибираємо старе
    b["offers"] = {k: o for k, o in b["offers"].items() if o["day"] >= today}
    b["skipped_days"] = [d for d in b["skipped_days"] if d >= today]
    for x in b["bookings"]:  # бронь скасовано в застосунку клубу -> день не бронюємо знову
        if x.get("status") == "gone" and x["day"] >= today and x["day"] not in b["skipped_days"]:
            b["skipped_days"].append(x["day"])
    b["failed"] = [k for k in b["failed"] if k[:10] >= today]
    b["bookings"] = [x for x in b["bookings"] if x["day"] >= (now.date() - timedelta(days=7)).isoformat()]

    step = cfg["slot_minutes"]
    clubs = free_by_club(state, step)
    open_offer_days = set()
    for oid, o in b["offers"].items():
        if o.get("status") != "open":
            continue
        courts = clubs.get((o["day"], o["src"]), {})
        still_free = all(t in courts.get(s["court"], set())
                         for s in segments_of(o) for t in range(s["start"], s["end"], step))
        if still_free:
            open_offer_days.add(o["day"])
        else:
            o["status"] = "gone"
            tg_edit(o.get("msg"), "⌛ Слот уже зайняли:\n" + describe(o, sources))

    bot_days, own_days, other_days = day_games(state, b, now)
    # дні з бронню бота не «тихі» для заміни на клуб вищого пріоритету, але звичайних сповіщень про них не треба
    quiet = own_days | open_offer_days | set(b["skipped_days"])
    # кандидати: у кожен день гра в клубі з найвищим пріоритетом, а в ньому - найраніша
    # (можна з частин на різних кортах одного клубу)
    by_day: dict[str, dict] = {}
    for (day, src), courts in sorted(clubs.items()):
        if src not in allowed or day in quiet or day < today:
            continue
        cur = bot_days.get(day)
        if cur and club_rank(cfg, src) >= club_rank(cfg, cur["src"]):
            continue  # уже є бронь у клубі не нижчого пріоритету
        plan = plan_game(courts, day, cfg, sources.get(src) or {})
        if not plan:
            continue
        start_dt = datetime.fromisoformat(f"{day}T{to_hm(plan['start'])}").replace(tzinfo=tz)
        if start_dt <= now:
            continue
        plan["src"] = src
        plan["key"] = f"{day}|{plan['start']}|" + "+".join(s["court"] for s in plan["segments"])
        if plan["key"] in b["failed"]:
            continue
        best = by_day.get(day)
        if not best or (club_rank(cfg, src), plan["start"]) < (club_rank(cfg, best["src"]), best["start"]):
            by_day[day] = plan

    auto_hours = bcfg.get("auto_min_lead_hours", 30)
    cancel_h = bcfg.get("cancel_limit_hours", 24)
    for day, item in sorted(by_day.items()):
        start_dt = datetime.fromisoformat(f"{day}T{to_hm(item['start'])}").replace(tzinfo=tz)
        lead_h = (start_dt - now).total_seconds() / 3600
        cur = bot_days.get(day)
        if cur:
            # заміна на клуб вищого пріоритету: лише поки обидві броні можна скасувати безкоштовно
            if lead_h < auto_hours or free_cancel_until(cur, tz, cancel_h) <= now:
                continue
            item["id"] = next_id(b)
            item["auto"] = True
            item["replaces"] = cur["id"]
            ok, extra = do_book(item, sources, court_ids, tz, force=True)
            if ok:
                extra += cancel_replaced(cur, b, sources, state)
                announce_booked(item, b, sources, tz, cancel_h, extra)
            else:
                b["failed"].append(item["key"])
                log(f"заміна на {item['key']} не вдалася: {extra}")
            continue
        if day in other_days:
            # у цей день уже є гра, яку бронював хтось інший (ви учасник) -> лише пропозиція кнопкою
            item["force"] = True
            why = f"У цей день у вас уже є гра (бронював {other_days[day]})"
        elif lead_h >= auto_hours:
            item["id"] = next_id(b)
            item["auto"] = True
            ok, extra = do_book(item, sources, court_ids, tz)
            if ok:
                announce_booked(item, b, sources, tz, cancel_h, extra)
                quiet.add(day)
            else:
                b["failed"].append(item["key"])
                if taken_first(extra):
                    tg_send(f"⏱ Не встиг: слот забронював хтось інший раніше\n{describe(item, sources)}\n"
                            f"Шукатиму інший час цього дня на наступній перевірці.")
                else:
                    tg_send(f"⚠️ Не вдалося забронювати\n{describe(item, sources)}\nПричина: {extra}")
            continue
        else:
            why = f"До гри менше ніж {auto_hours} год"
        oid = next_id(b)
        item["status"] = "open"
        item["msg"] = tg_send(
            f"🎾 Вільний корт. Забронювати?\n{describe(item, sources)}\n"
            f"({why}, тому питаю. Скасувати пізніше ніж за {cancel_h} год до гри може бути неможливо.)",
            [[("✅ Забронювати", f"b:{oid}"), ("Пропустити", f"s:{oid}")]])
        b["offers"][oid] = item
        quiet.add(day)
    return quiet | set(bot_days)


# ---------------------------------------------------------------- Telegram buttons

def handle_callback(cq: dict, state: dict, cfg: dict, tz: ZoneInfo) -> None:
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    msg = cq.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != chat_id:
        return
    tg("answerCallbackQuery", {"callback_query_id": cq["id"]})
    data = str(cq.get("data") or "")
    kind, _, oid = data.partition(":")
    b = bstate(state)
    sources = {s["short"]: s for s in cfg["sources"]}
    court_ids = state.get("court_ids", {})
    now = datetime.now(tz)
    mid = msg.get("message_id")

    if kind in ("b", "s"):
        o = b["offers"].get(oid)
        if not o or o.get("status") != "open":
            tg_edit(mid, (msg.get("text") or "") + "\n\n(пропозиція вже неактуальна)")
            return
        if kind == "s":
            o["status"] = "skipped"
            b["skipped_days"].append(o["day"])
            tg_edit(mid, "Пропущено:\n" + describe(o, sources))
            return
        if any(x["day"] == o["day"] for x in active_bookings(b, now)):
            o["status"] = "gone"
            tg_edit(mid, "На цей день уже є бронь:\n" + describe(o, sources))
            return
        o["id"] = oid
        o["auto"] = False
        ok, extra = do_book(o, sources, court_ids, tz, force=bool(o.get("force")))
        if ok:
            o["status"] = "booked"
            b["bookings"].append(dict(o, status="active", msg=mid))
            cost = f"\nЦіна: {o['cost']:g} zł (оплата в клубі)" if o.get("cost") else ""
            tg_edit(mid, f"✅ Заброньовано\n{describe(o, sources)}{cost}\n"
                         f"{cancel_text(o, tz, (cfg.get('booking') or {}).get('cancel_limit_hours', 24))}"
                         f"{extra}\n{my_url(sources[o['src']])}",
                    [[("❌ Скасувати бронь", f"c:{oid}")]])
            send_calendar(o, sources[o["src"]], tz, f"{cost.strip()}\n"
                          f"{cancel_text(o, tz, (cfg.get('booking') or {}).get('cancel_limit_hours', 24))}")
        else:
            o["status"] = "failed"
            tg_edit(mid, f"⚠️ Не вдалося забронювати\n{describe(o, sources)}\nПричина: {extra}")
        return

    if kind == "c":
        x = next((x for x in b["bookings"] if x.get("id") == oid and x.get("status") == "active"), None)
        if not x:
            tg_edit(mid, (msg.get("text") or "") + "\n\n(бронь не знайдено або вже скасовано)")
            return
        try:
            client = client_for(sources[x["src"]])
            client.login()
            for u in x.get("uuids") or [x["uuid"]]:
                client.cancel(u)
        except T4UError as exc:
            tg_send(f"⚠️ Не вдалося скасувати бронь\n{describe(x, sources)}\nПричина: {exc}\n"
                    f"Скасуйте в застосунку: {my_url(sources[x['src']])}")
            return
        x["status"] = "cancelled"
        b["skipped_days"].append(x["day"])  # не бронювати цей день знову автоматично
        tg_edit(mid, "🗑 Бронь скасовано\n" + describe(x, sources))
        forget_game(state, x)


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def poll(seconds: int) -> None:
    """Слухає натискання кнопок seconds секунд (long polling Telegram)."""
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["timezone"])
    if not os.environ.get("TELEGRAM_BOT_TOKEN") or not (cfg.get("booking") or {}).get("enabled"):
        time.sleep(max(seconds, 0))
        return
    end = time.time() + seconds
    while True:
        left = int(end - time.time())
        if left <= 0:
            return
        state = load_state()
        offset = state.get("tg_offset", 0)
        updates = tg("getUpdates", {"offset": offset, "timeout": min(left, 50),
                                    "allowed_updates": ["callback_query"]}, timeout=min(left, 50) + 15)
        if updates is None:
            time.sleep(min(10, max(end - time.time(), 0)))
            continue
        if not updates:
            continue
        state = load_state()
        for u in updates:
            state["tg_offset"] = u["update_id"] + 1
            if u.get("callback_query"):
                try:
                    handle_callback(u["callback_query"], state, cfg, tz)
                except Exception as exc:  # noqa: BLE001
                    log(f"callback: {type(exc).__name__}: {exc}")
        save_state(state)


def check() -> int:
    """Ручна перевірка: вхід і дні з вашими бронями в кожному клубі. Нічого не бронює."""
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    rc = 0
    for src in cfg["sources"]:
        if src["short"] not in (cfg.get("booking") or {}).get("sources", []):
            continue
        client = client_for(src)
        try:
            client.login()
            print(f"{src['short']}: вхід OK; дні з вашими бронями: {sorted(client.my_days()) or '-'}")
            if isinstance(client, Twojtenis):  # діагностика: як twojtenis позначає скасовані броні (без особистих даних)
                today = date.today()
                q = urllib.parse.urlencode({"from": today.isoformat(), "to": (today + timedelta(days=40)).isoformat()})
                for it in client._req("GET", f"{client.svc}/api/v1/bookings/my?{q}") or []:
                    if not isinstance(it, dict):
                        continue
                    flags = {k: v for k, v in it.items() if any(w in k.lower() for w in
                             ("status", "cancel", "delete", "state", "active", "paid"))}
                    print(f"  {str(it.get('date'))[:10]} {str(it.get('startTime'))[:5]}-{str(it.get('endTime'))[:5]} "
                          f"{it.get('locationName')} id={str(it.get('id'))[:8]} {flags}")
        except T4UError as exc:
            print(f"{src['short']}: ПОМИЛКА {exc}")
            rc = 1
    return rc


# ---------------------------------------------------------------- синхронізація з календарем

def _dt_from(it: dict, keys: tuple[str, ...], day_hint: str = "") -> datetime | None:
    """Дістає дату-час із броні tenis4u, у якому б вигляді вона не була."""
    for k in keys:
        v = it.get(k)
        if isinstance(v, str) and len(v) >= 16:
            try:
                return datetime.fromisoformat(v.replace("Z", "+00:00").replace("/", "-")[:25])
            except ValueError:
                continue
        if isinstance(v, dict) and "hour" in v and day_hint:
            return datetime.fromisoformat(f"{day_hint}T{int(v['hour']):02d}:{int(v.get('minute', 0)):02d}")
        if isinstance(v, str) and len(v) in (5, 8) and ":" in v and day_hint:
            return datetime.fromisoformat(f"{day_hint}T{v[:5]}")
    return None


def _name_from(it: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        v = it.get(k)
        if isinstance(v, dict):
            v = v.get("name") or v.get("title")
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _shape(it: dict) -> str:
    """Лише назви полів (без значень) - для діагностики в публічному журналі."""
    return ", ".join(f"{k}{'{' + ','.join(v.keys()) + '}' if isinstance(v, dict) else ''}" for k, v in it.items())


def collect_my_bookings(cfg: dict, tz: ZoneInfo) -> list[tuple[dict, dict, str]]:
    """[(item для make_ics, src, примітка)] усіх ваших майбутніх броней у клубах з config.json."""
    now = datetime.now(tz)
    out: list[tuple[dict, dict, str]] = []
    seen: set[tuple] = set()

    t4u_srcs = [s for s in cfg["sources"] if s.get("type") == "tenis4u" and s.get("enabled", True)]
    if t4u_srcs and os.environ.get("TENIS4U_LOGIN"):
        client = Tenis4u(t4u_srcs[0])
        client.login()
        shown: set[str] = set()
        for path, it in client.my_reservations():
            if path not in shown:
                shown.add(path)
                print(f"tenis4u {path}: поля броні: {_shape(it)}")
            status = str(it.get("status") or it.get("reservation_status") or "").upper()
            if any(s in status for s in ("CANCEL", "DELETED", "REJECT")):
                continue
            day = ""
            for k in ("date", "day", "start_date"):
                if isinstance(it.get(k), str) and len(it[k]) >= 10:
                    day = it[k][:10].replace("/", "-")
                    break
            start = _dt_from(it, ("start_time", "starts_at", "startTime", "start", "begin", "begin_time"), day)
            end = _dt_from(it, ("end_time", "ends_at", "endTime", "end", "end_hour"), day)
            if not start or not end:
                print(f"tenis4u {path}: не зміг розібрати час броні")
                continue
            start = start.astimezone(tz) if start.tzinfo else start.replace(tzinfo=tz)
            end = end.astimezone(tz) if end.tzinfo else end.replace(tzinfo=tz)
            if end <= now:
                continue
            c = it.get("court")
            court_id = it.get("court_id") or (c.get("id") if isinstance(c, dict) else None)
            club = _name_from(it, ("court_name", "courtName", "court", "club_name", "clubName", "club"))
            src = next((s for s in t4u_srcs if court_id and int(s["court_id"]) == int(court_id)), None)
            if not src:
                src = next((s for s in t4u_srcs if club and (s["name"].lower() in club.lower()
                                                            or club.lower() in s["name"].lower())), None)
            src = src or {"short": "tenis4u", "name": club or "tenis4u", "type": "tenis4u"}
            station = _name_from(it, ("station_name", "stationName", "station")) or "корт"
            station = station.split(": ", 1)[-1]
            station = station[:1].upper() + station[1:]
            key = (start.isoformat(), src["short"])
            if key in seen:
                continue
            seen.add(key)
            uid = it.get("public_uuid") or it.get("uuid") or it.get("id")
            item = {"day": start.date().isoformat(), "start": start.hour * 60 + start.minute,
                    "end": start.hour * 60 + start.minute + int((end - start).total_seconds() // 60),
                    "court": f"{src['short']}{SEP}{station}", "src": src["short"], "uuid": str(uid) if uid else None}
            price = it.get("total_price") or it.get("price") or it.get("cost")
            out.append((item, src, f"Ціна: {price} zł" if price else ""))

    tt_srcs = [s for s in cfg["sources"] if s.get("type") == "twojtenis" and s.get("enabled", True)]
    if tt_srcs and os.environ.get("TWOJTENIS_LOGIN"):
        client = Twojtenis(tt_srcs[0])
        client.login()
        for b in client.my_bookings():
            day, st, en = str(b.get("date"))[:10], str(b.get("startTime"))[:5], str(b.get("endTime"))[:5]
            start = datetime.fromisoformat(f"{day}T{st}").replace(tzinfo=tz)
            s_min = int(st[:2]) * 60 + int(st[3:5])
            e_min = int(en[:2]) * 60 + int(en[3:5]) or 24 * 60
            if start + timedelta(minutes=e_min - s_min) <= now:
                continue
            src = next((s for s in tt_srcs if s["club_id"] == b.get("clubId")), None) \
                or {"short": "twojtenis", "name": b.get("clubName") or "twojtenis", "type": "twojtenis"}
            item = {"day": day, "start": s_min, "end": e_min, "src": src["short"],
                    "court": f"{src['short']}{SEP}{b.get('locationName') or 'корт'}", "uuid": b.get("id")}
            note = []
            if b.get("price"):
                note.append(f"Ціна: {b['price']} zł")
            if b.get("cancelUntil"):
                item["cancel_until"] = str(b["cancelUntil"])
                note.append(cancel_text(item, tz, 24))
            out.append((item, src, "\n".join(note)))
    return sorted(out, key=lambda x: (x[0]["day"], x[0]["start"]))


PTMATES_URL = "https://ptmates.com"
BLONIA_REFRESH_SEC = 1800  # як часто перечитувати ваші броні Błonia (токен входу зберігається на добу)


_PT_CSRF: list[str] = []
_PT_JAR: dict[str, str] = {}  # поточні cookie PTmates (як у браузері)


def _parse_cookie_header(s: str) -> dict[str, str]:
    s = s.strip()
    if s and "=" not in s.rstrip("="):  # у секрет вставлено лише значення куки -> це кука session
        return {"session": s}
    out = {}
    for part in s.replace("\n", ";").split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def _pt_jar_init(pm: dict) -> None:
    """Cookie з секрету PTMATES_COOKIE + новіші, які сайт видав раніше (зберігаються в стані).
    Якщо ви оновили секрет, беремо його, а не старі збережені."""
    import hashlib
    secret = os.environ.get("PTMATES_COOKIE", "").strip()
    sh = hashlib.sha1(secret.encode()).hexdigest()
    _PT_JAR.clear()
    _PT_JAR.update(_parse_cookie_header(secret))
    if pm.get("secret_hash") == sh:
        _PT_JAR.update(pm.get("jar") or {})
    pm["secret_hash"] = sh


def _pt_cookie() -> str:
    return "; ".join(f"{k}={v}" for k, v in _PT_JAR.items())


def _pt_absorb(headers) -> None:
    """Сайт видав нові cookie (Set-Cookie) -> запам'ятовуємо, як браузер."""
    for sc in headers.get_all("Set-Cookie") or []:
        first, *attrs = sc.split(";")
        if "=" not in first:
            continue
        k, v = first.strip().split("=", 1)
        low = ";".join(attrs).lower()
        if not v or "max-age=0" in low or "expires=thu, 01 jan 1970" in low:
            _PT_JAR.pop(k, None)
        else:
            _PT_JAR[k] = v


def _pt_csrf() -> str:
    """CSRF-токен, який сайт кладе в <meta name="csrf-token"> (так само робить сам браузер)."""
    if not _PT_CSRF:
        import re
        req = urllib.request.Request(PTMATES_URL + "/calendar", headers={
            "Cookie": _pt_cookie(), "User-Agent": "padel-slot-monitor/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            _pt_absorb(resp.headers)
            html = resp.read().decode("utf-8", "replace")
        m = re.search(r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)', html) or \
            re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']csrf-token', html)
        _PT_CSRF.append(m.group(1) if m else "")
    return _PT_CSRF[0]


def _pt(method: str, path: str, body=None):
    """Запит до PTmates з вашою сесією (секрет PTMATES_COOKIE)."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "padel-slot-monitor/1.0"}
    if method != "GET":
        headers.update({"X-CSRF-Token": _pt_csrf(), "Origin": PTMATES_URL, "Referer": f"{PTMATES_URL}/calendar"})
    headers["Cookie"] = _pt_cookie()
    req = urllib.request.Request(PTMATES_URL + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # PTmates інколи відповідає повільно
            _pt_absorb(resp.headers)
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise T4UError(f"PTmates HTTP {exc.code} {method} {path}: {exc.read()[:200]!r}") from None
    return json.loads(raw) if raw.strip() else {}


def _pt_delete_forms(rid: str) -> list[tuple[str, dict]]:
    """Форми «Видалити гру» для гри rid зі сторінки «Мої ігри»: [(адреса, приховані поля)]."""
    import html as htmlmod
    import re
    req = urllib.request.Request(PTMATES_URL + "/my-games", headers={
        "Cookie": _pt_cookie(), "User-Agent": "padel-slot-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        _pt_absorb(resp.headers)
        page = resp.read().decode("utf-8", "replace")
    keys = {rid, rid.removeprefix("local-"), urllib.parse.quote(rid, safe="")}
    out = []
    for f in re.findall(r"<form\b.*?</form>", page, re.S | re.I):
        head = f[:f.find(">") + 1]
        if "js-confirm-delete-game" not in head:
            continue
        m = re.search(r'action=["\']([^"\']+)', head)
        action = htmlmod.unescape(m.group(1)) if m else ""
        if not action or not any(k and k in action for k in keys):
            continue
        fields = {}
        for tag in re.findall(r"<input\b[^>]*>", f, re.I):
            attrs = dict((k.lower(), htmlmod.unescape(v)) for k, v in re.findall(r'(\w[\w-]*)=["\']([^"\']*)', tag))
            if attrs.get("type", "").lower() == "hidden" and attrs.get("name"):
                fields[attrs["name"]] = attrs.get("value", "")
        out.append((action, fields))
    return out


def _pt_delete_game(rid: str) -> bool:
    """Видаляє вашу гру PTmates так само, як кнопка «Видалити гру» у «Мої ігри». True - гри більше немає."""
    forms = _pt_delete_forms(rid)
    if not forms:
        return False
    action, fields = forms[0]
    url = action if action.startswith("http") else PTMATES_URL + action
    if not url.startswith(PTMATES_URL + "/"):
        return False  # ніколи не надсилаємо форму на чужу адресу
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode("utf-8"), method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": _pt_csrf(),
        "Origin": PTMATES_URL, "Referer": f"{PTMATES_URL}/my-games",
        "Cookie": _pt_cookie(), "User-Agent": "padel-slot-monitor/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            _pt_absorb(resp.headers)
            resp.read()
    except urllib.error.HTTPError as exc:
        raise T4UError(f"PTmates HTTP {exc.code} POST {action}: {exc.read()[:200]!r}") from None
    return not _pt_delete_forms(rid)  # перевіряємо: форми видалення цієї гри вже немає


def _norm(s: str) -> str:
    return str(s or "").lower().replace("ł", "l").replace("ó", "o").replace("ń", "n").strip()


def ptmates_publish(data: dict, state: dict, cfg: dict, tz: ZoneInfo) -> bool:
    """1) броні Błonia -> ігри в PTmates («Blonia Sport», без клубу);
    2) ігри з tenis4u, якими ви керуєте, -> публічні; 3) у всі ваші ігри додає вас учасником.
    Повертає True, якщо щось змінив (тоді календар треба перечитати)."""
    me = str(data.get("currentUserContactId") or "")
    if not me:
        return False
    now = datetime.now(tz)
    pm = state.setdefault("ptmates", {"hash": {}})
    changed = False

    # --- Błonia: ваші броні з twojtenis (кеш на 3 год; раніше, якщо бот щойно забронював Błonia)
    tt_src = next((s for s in cfg["sources"] if s.get("type") == "twojtenis" and s.get("enabled", True)), None)
    cache = pm.setdefault("blonia", {"ts": 0, "items": []})
    bot_new = any(x.get("src") == (tt_src or {}).get("short") and x.get("uuid") not in
                  {i["id"] for i in cache["items"]} for x in active_bookings(bstate(state), now))
    dead = pm.setdefault("dead_blonia", {})  # "ДАТАTчас" скасованих броней Błonia -> день
    today = now.date().isoformat()
    for k in [k for k, d in dead.items() if d < today]:
        dead.pop(k)
    for name in ("hidden", "del_warned"):
        old = pm.get(name) or {}
        for k in [k for k, d in old.items() if d < today]:
            old.pop(k)
    if tt_src and os.environ.get("TWOJTENIS_LOGIN") and (time.time() - cache["ts"] > BLONIA_REFRESH_SEC or bot_new):
        try:
            c = Twojtenis(tt_src)
            c.login()
            try:
                mine = c.my_bookings()
            except T4UError as exc:
                if "HTTP 401" not in str(exc):
                    raise
                c.login(fresh=True)
                mine = c.my_bookings()
            old_items = list(cache["items"])
            cache["items"] = [{"id": str(b.get("id")), "day": str(b.get("date"))[:10],
                               "start": str(b.get("startTime"))[:5], "end": str(b.get("endTime"))[:5],
                               "court": b.get("locationName") or "", "price": b.get("price")}
                              for b in mine if b.get("clubId") == tt_src["club_id"]]
            alive_starts = {f"{i['day']}T{i['start']}" for i in cache["items"]}
            alive_ids = {i["id"] for i in cache["items"]}
            for i in old_items:  # бронь зникла з twojtenis (скасована) -> прибрати з календаря і PTmates
                start = f"{i['day']}T{i['start']}"
                if i["id"] not in alive_ids and start not in alive_starts and start > now.strftime("%Y-%m-%dT%H:%M"):
                    dead[start] = i["day"]
                    remove_calendar({"cal_uid": f"{blonia_uid(i['day'], to_min(i['start']))}@padel-monitor"})
                    print(f"ptmates/blonia: бронь {start} {i['court']} скасовано - прибираю з календаря і PTmates")
            for s in alive_starts:  # ту саму годину забронювали знову
                dead.pop(s, None)
            cache["ts"] = time.time()
        except T4UError as exc:
            log(f"ptmates/blonia: {exc}")
    created = pm.setdefault("created", {})  # twojtenis id -> так, гру в PTmates уже створено
    just_made: set[str] = set()  # початки ігор Błonia, створених у цьому запуску
    existing = {(str(r.get("starts_at"))[:16], _norm(r.get("title"))) for r in data["reservations"]}
    for b in cache["items"]:
        start = f"{b['day']}T{b['start']}"
        if b["id"] in created or start in dead or datetime.fromisoformat(start).replace(tzinfo=tz) <= now:
            continue
        if any(s == start and "blonia" in t for s, t in existing):
            created[b["id"]] = "found"
            continue
        dur = (int(b["end"][:2]) * 60 + int(b["end"][3:5]) or 24 * 60) - (int(b["start"][:2]) * 60 + int(b["start"][3:5]))
        try:
            _pt("POST", "/api/games/custom", {"title": "Blonia Sport", "station_name": b["court"], "starts_at": start,
                                              "duration_minutes": str(dur), "price": str(b.get("price") or ""),
                                              "club_id": None})
            created[b["id"]] = "created"
            just_made.add(start)
            changed = True
            print(f"ptmates: створено гру Błonia {start} {b['court']}")
        except T4UError as exc:
            log(f"ptmates/custom: {exc}")
    if changed:  # перечитуємо, щоб нові ігри пройшли крок «додати вас учасником»
        data.update(_pt("GET", "/api/calendar/bootstrap"))

    # --- публічність і участь
    first_had = "had_me" not in pm
    had_me = pm.setdefault("had_me", {})  # ігри, де ви вже були в складі -> день
    left = pm.setdefault("left", {})  # ігри, з яких ви вийшли самі -> день (бот вас туди не повертає)
    for d in (had_me, left):
        for k in [k for k, v in d.items() if v < today]:
            d.pop(k)
    for r in data["reservations"]:
        rid = str(r.get("id"))
        if str(r.get("ends_at", ""))[:19] <= now.strftime("%Y-%m-%dT%H:%M:%S"):
            continue
        print(f"ptmates: гра {str(r.get('starts_at'))[:16]} {r.get('title')}: джерело={r.get('source')} "
              f"керую={r.get('can_manage')} статус={r.get('status')} "
              f"видимість={data.get('privacyByReservationId', {}).get(rid)} "
              f"я_учасник={me in (data.get('playersByReservationId', {}).get(rid) or [])}")
        if not r.get("can_manage"):
            continue
        if any(s in str(r.get("status") or "").upper() for s in ("CANCEL", "DELETED", "REJECT")):
            continue
        players = list(data.get("playersByReservationId", {}).get(rid) or [])
        if "blonia" in _norm(r.get("title")) and str(r.get("starts_at"))[:16] in dead:
            # бронь у Błonia скасовано -> видаляємо гру (кнопка «Видалити гру» у «Мої ігри»);
            # якщо не вийде - ховаємо її і виходимо зі складу
            hidden = pm.setdefault("hidden", {})
            try:
                if _pt_delete_game(rid):
                    changed = True
                    print(f"ptmates: гру Błonia {str(r.get('starts_at'))[:16]} видалено")
                    continue
                log(f"ptmates/delete {rid[:8]}: форми видалення на сторінці «Мої ігри» не знайдено")
            except Exception as exc:  # noqa: BLE001 - не має ламати синхронізацію
                log(f"ptmates/delete {rid[:8]}: {type(exc).__name__}: {str(exc)[:200]}")
            warned = pm.setdefault("del_warned", {})
            if rid not in warned:
                warned[rid] = str(r.get("starts_at"))[:10]
                tg_send(f"⚠️ PTmates: не вдалося видалити скасовану гру Błonia {str(r.get('starts_at'))[:16]} "
                        f"(сховав її). Видаліть вручну: Мої ігри → ⋯ → Видалити гру.")
            if rid in hidden:
                continue
            try:
                res = _pt("POST", f"/api/reservations/{rid}/manage", {
                    "players": [p for p in players if p != me], "is_public": False, "privacy_mode": "PERSONAL",
                    "community_ids": [], "max_players": int(data.get("maxPlayersByReservationId", {}).get(rid) or 4),
                    "invited_user_ids": [], "player_order": [f"pid:{p}" for p in players if p != me]})
                if isinstance(res, dict) and res.get("ok") is False:
                    raise T4UError(str(res.get("error") or res)[:200])
                hidden[rid] = str(r.get("starts_at"))[:10]
                changed = True
                print(f"ptmates: гру Błonia {str(r.get('starts_at'))[:16]} приховано, вас прибрано зі складу")
            except T4UError as exc:
                log(f"ptmates/hide {rid[:8]}: {exc}")
                try:
                    _pt("POST", f"/my-games/owned/{rid}/remove-me")
                    hidden[rid] = str(r.get("starts_at"))[:10]
                    changed = True
                except Exception as exc2:  # noqa: BLE001 - відповідь може бути не JSON
                    log(f"ptmates/remove-me {rid[:8]}: {exc2}")
                    tg_send(f"⚠️ PTmates: не вдалося прибрати скасовану гру Błonia {str(r.get('starts_at'))[:16]}. "
                            f"Приберіть її вручну на ptmates.com ({exc2})")
            continue
        privacy = str(data.get("privacyByReservationId", {}).get(rid) or "PERSONAL").upper()
        from_t4u = str(r.get("source") or "").upper() == "API"
        want_public = from_t4u or "blonia" in _norm(r.get("title"))  # tenis4u і Blonia Sport -> публічні
        # вас додаємо в гру лише один раз: якщо ви вже були в складі і вийшли - більше не додаємо
        # (при першому запуску цієї перевірки ігри, де вас зараз немає, теж вважаються «вийшли»)
        if me in players:
            had_me[rid] = str(r.get("starts_at"))[:10]
        elif rid in had_me or (first_had and str(r.get("starts_at"))[:16] not in just_made):
            had_me[rid] = str(r.get("starts_at"))[:10]
            if rid not in left:
                print(f"ptmates: {r.get('title')} {str(r.get('starts_at'))[:16]}: ви вийшли зі складу - не додаю")
            left[rid] = str(r.get("starts_at"))[:10]
        if rid in left and me not in players:
            continue
        if me in players and (privacy == "PUBLIC" or not want_public):
            continue
        invites = data.get("invitesByReservationId", {}).get(rid) or []
        order = list(data.get("playerOrderByReservationId", {}).get(rid) or [f"pid:{p}" for p in players])
        new_privacy = "PUBLIC" if want_public else privacy
        body = {
            "players": [me] + [p for p in players if p != me],
            "is_public": new_privacy == "PUBLIC",
            "privacy_mode": new_privacy,
            "community_ids": [] if new_privacy != "COMMUNITY" else
            list(data.get("reservationCommunityIdsByReservationId", {}).get(rid) or []),
            "max_players": int(data.get("maxPlayersByReservationId", {}).get(rid) or 4),
            "invited_user_ids": [i["user_id"] for i in invites if i.get("user_id")
                                 and str(i.get("status") or "").upper() not in ("DECLINED", "CANCELED")],
            "player_order": [f"pid:{me}"] + [k for k in order if k != f"pid:{me}"],
        }
        try:
            _pt("POST", f"/api/reservations/{rid}/manage", body)
            changed = True
            print(f"ptmates: {r.get('title')} {str(r.get('starts_at'))[:16]}: "
                  f"{'публічна, ' if want_public and privacy != 'PUBLIC' else ''}учасник {'додано' if me not in players else 'є'}")
        except T4UError as exc:
            log(f"ptmates/manage {rid[:8]}: {exc}")
    try:
        changed |= ptmates_orphans(data, state, cfg, tz)
    except Exception as exc:  # noqa: BLE001 - не має ламати синхронізацію
        log(f"ptmates/orphans: {type(exc).__name__}: {str(exc)[:200]}")
    return changed


def _my_games_cards() -> list[dict]:
    """Ігри зі сторінки «Мої ігри», які можна видалити: [{rid, action, start, text, skeleton, attrs}]."""
    import html as htmlmod
    import re
    req = urllib.request.Request(PTMATES_URL + "/my-games", headers={
        "Cookie": _pt_cookie(), "User-Agent": "padel-slot-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        _pt_absorb(resp.headers)
        page = resp.read().decode("utf-8", "replace")
    out, prev = [], 0
    for m in re.finditer(r"<form\b[^>]*>", page, re.I):
        head = m.group(0)
        if "js-confirm-delete-game" not in head:
            continue
        a = re.search(r'action=["\']([^"\']+)', head)
        action = htmlmod.unescape(a.group(1)) if a else ""
        ma = re.search(r"/my-games/owned/([^/]+)/", action)
        card = page[max(prev, m.start() - 6000):m.start()]  # картка гри - HTML перед формою видалення
        prev = m.end()
        iso = (re.findall(r"data-starts?(?:-at)?=[\"'](\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", card)
               or re.findall(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", card))
        near = card[-2500:]
        if not iso:  # дата словами: «вівторок, 8 грудня» … «21:30»
            plain = re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", card)))
            months = {"січ": 1, "лют": 2, "берез": 3, "квіт": 4, "трав": 5, "черв": 6, "лип": 7, "серп": 8,
                      "верес": 9, "жовт": 10, "листоп": 11, "груд": 12,
                      "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8,
                      "sep": 9, "oct": 10, "nov": 11, "dec": 12,
                      "sty": 1, "lut": 2, "kwi": 4, "maj": 5, "cze": 6, "lip": 7, "sie": 8, "wrz": 9,
                      "paź": 10, "paz": 10, "lis": 11, "gru": 12}
            dm = None
            for mm in re.finditer(r"\b(\d{1,2})\s+([^\W\d_]{3,})", plain):
                mon = next((n for p, n in months.items() if mm.group(2).lower().startswith(p)), 0)
                if mon:
                    dm = (int(mm.group(1)), mon, mm.end())
            tm = re.findall(r"\b([01]\d|2[0-3]):([0-5]\d)\b", plain[dm[2]:]) if dm else []
            if dm and tm:
                today = date.today()
                y = today.year + (1 if dm[1] < today.month - 1 else 0)
                try:
                    iso = [(date(y, dm[1], dm[0]).isoformat(), f"{tm[0][0]}:{tm[0][1]}")]
                except ValueError:
                    iso = []
        text = re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", near))).strip()
        out.append({
            "rid": urllib.parse.unquote(ma.group(1)) if ma else "", "action": action,
            "start": f"{iso[-1][0]}T{iso[-1][1]}" if iso else "",
            "text": text,
            # для діагностики без особистих даних: лише теги/класи і data-атрибути з датами
            "skeleton": " ".join(f"{t}.{c.replace(' ', '.')}" for t, c in
                                 re.findall(r"<(\w+)\b[^>]*?class=[\"']([^\"']*)[\"']", near))[-600:],
            "attrs": {k: v for k, v in re.findall(r"(data-[\w-]+)=[\"']([^\"']*)[\"']", near)
                      if re.search(r"\d{4}-\d{2}-\d{2}|\d{2}:\d{2}", v)},
        })
    return out


def ptmates_orphans(data: dict, state: dict, cfg: dict, tz: ZoneInfo) -> bool:
    """Ваші ігри, яких уже немає в календарі PTmates (бронь у клубі скасовано), але які лишились у «Мої ігри»
    -> видаляємо. Лише майбутні ігри наших клубів, відсутні дві синхронізації поспіль, і лише якщо клуб
    підтверджує, що активної броні на цей день немає."""
    now = datetime.now(tz)
    pm = state.setdefault("ptmates", {"hash": {}})
    in_cal = {str(r.get("id")) for r in data["reservations"]}
    horizon = max((str(r.get("starts_at"))[:16] for r in data["reservations"]), default="")
    cards = _my_games_cards()
    orphans = [c for c in cards if c["rid"] and c["rid"] not in in_cal]
    seen = pm.setdefault("orphans", {})
    for k in [k for k in seen if k not in {c["rid"] for c in orphans}]:
        seen.pop(k)
    diag = []
    clubs = {"fame": "tenis4u", "padel house": "tenis4u", "blonia": "twojtenis"}
    t4u_days: set[str] | None = None
    changed = False
    for c in orphans:
        seen[c["rid"]] = seen.get(c["rid"], 0) + 1
        club = next((k for k in clubs if k in _norm(c["text"])), "")
        why = ""
        if not c["start"]:
            why = "не знайшов дату гри в картці"
        elif not (now.strftime("%Y-%m-%dT%H:%M") < c["start"] <= horizon):
            why = "гра не в майбутньому або поза періодом календаря"
        elif not club:
            why = "не наш клуб"
        elif seen[c["rid"]] < 2:
            why = "чекаю ще одну синхронізацію"
        elif clubs[club] == "tenis4u":
            if t4u_days is None:
                src = next((s for s in cfg["sources"] if s.get("type") == "tenis4u" and s.get("enabled", True)), None)
                if not src or not os.environ.get("TENIS4U_LOGIN"):
                    t4u_days = {"?"}
                else:
                    cl = Tenis4u(src)
                    cl.login()
                    t4u_days = cl.my_days()
            if "?" in t4u_days or c["start"][:10] in t4u_days:
                why = "у tenis4u на цей день є активна бронь"
        elif clubs[club] == "twojtenis":
            if c["start"] in {f"{i['day']}T{i['start']}" for i in (pm.get("blonia") or {}).get("items", [])}:
                why = "у Błonia ця бронь активна"
        if not why:
            if _pt_delete_game(c["rid"]):
                changed = True
                seen.pop(c["rid"], None)
                print(f"ptmates: залишок скасованої гри {c['start']} ({club}) видалено")
                why = "видалено"
            else:
                why = "видалити не вдалося"
                warned = pm.setdefault("del_warned", {})
                if c["rid"] not in warned:
                    warned[c["rid"]] = c["start"][:10] or now.date().isoformat()
                    tg_send(f"⚠️ PTmates: не вдалося видалити скасовану гру {c['start'].replace('T', ' ')}. "
                            f"Видаліть вручну: Мої ігри → ⋯ → Видалити гру.")
        print(f"ptmates/orphan {c['rid'][:12]} {c['start'] or '?'} {club or '?'}: {why}")
        diag.append({"rid": c["rid"][:12], "start": c["start"], "club": club, "why": why,
                     "skeleton": c["skeleton"], "attrs": c["attrs"]})
    try:
        (ROOT / "data" / "ptmates_diag.json").write_text(json.dumps(
            {"ts": now.isoformat(timespec="minutes"), "cards": len(cards), "orphans": diag},
            ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except OSError:
        pass
    return changed


def ptmates_sync() -> int:
    """Ігри з календаря PTmates (свої і ті, куди вас запросили) -> календар iCloud.
    Додає/оновлює майбутні, прибирає скасовані або відхилені. Кука сесії - секрет PTMATES_COOKIE."""
    import hashlib
    import icloud_cal
    cookie = os.environ.get("PTMATES_COOKIE", "").strip()
    if not cookie or not icloud_cal.configured():
        return 0
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["timezone"])
    state = load_state()
    pm = state.setdefault("ptmates", {"hash": {}})
    _pt_jar_init(pm)
    before = dict(_PT_JAR)
    req = urllib.request.Request(f"{PTMATES_URL}/api/calendar/bootstrap", headers={
        "Cookie": _pt_cookie(), "Accept": "application/json", "User-Agent": "padel-slot-monitor/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            _pt_absorb(resp.headers)
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data.get("reservations"), list):
            raise ValueError("немає reservations")
    except Exception as exc:  # noqa: BLE001 - сесія закінчилась (редирект на /login) або сайт недоступний
        log(f"ptmates: {type(exc).__name__}: {str(exc)[:150]}")
        pm["jar"] = dict(_PT_JAR)
        n = pm.get("fails", 0) + 1
        pm["fails"] = n
        if n == 3 and not pm.get("warned"):
            pm["warned"] = True
            tg_send("⚠️ PTmates: не вдається прочитати календар (схоже, сесія закінчилась). "
                    "Увійдіть на ptmates.com і оновіть секрет PTMATES_COOKIE.")
        save_state(state)
        return 1
    pm.pop("fails", None)
    pm.pop("warned", None)
    if _PT_JAR != before:
        print(f"ptmates: сайт оновив cookie ({', '.join(sorted(k for k in _PT_JAR if before.get(k) != _PT_JAR[k]))})")
    # лише майбутні ігри (сайт віддає всі одним запитом, фільтра за датою немає)
    _now_s = datetime.now(tz).strftime("%Y-%m-%dT%H:%M:%S")
    data["reservations"] = [r for r in data["reservations"] if str(r.get("ends_at", ""))[:19] > _now_s]
    try:
        ptmates_publish(data, state, cfg, tz)
    except Exception as exc:  # noqa: BLE001 - публікація не має ламати календар
        log(f"ptmates_publish: {type(exc).__name__}: {exc}")
    data["reservations"] = [r for r in data["reservations"] if str(r.get("ends_at", ""))[:19] > _now_s]
    # гра Błonia в PTmates = бронь twojtenis: та сама подія в календарі (без дубліката)

    now = datetime.now(tz)
    cal = None
    me = str(data.get("currentUserName") or "")
    seen: set[str] = set()
    changes: list[str] = []
    games: list[dict] = []  # ваші живі майбутні ігри: бот за ними вирішує, бронювати сам чи лише запропонувати
    for r in data["reservations"]:
        try:
            start = datetime.fromisoformat(str(r["starts_at"])[:19]).replace(tzinfo=tz)
            end = datetime.fromisoformat(str(r["ends_at"])[:19]).replace(tzinfo=tz)
        except (KeyError, ValueError):
            continue
        if end <= now:
            continue
        rid = str(r.get("id"))
        if "blonia" in _norm(r.get("title")):
            rid = blonia_uid(start.date().isoformat(), start.hour * 60 + start.minute)
        uid = f"{rid}@padel-monitor"
        seen.add(uid)
        status = str(r.get("status") or "").upper()
        part = str(r.get("participation_status") or "").upper()
        dead = any(s in status for s in ("CANCEL", "DELETED", "REJECT")) or part in ("DECLINED", "REJECTED", "LEFT", "REMOVED")
        if "blonia" in _norm(r.get("title")) and f"{start:%Y-%m-%dT%H:%M}" in (pm.get("dead_blonia") or {}):
            dead = True  # бронь у Błonia скасовано (гра в PTmates лишилась прихованою)
        club = str(r.get("title") or "Падел").strip()
        station = str(r.get("station_name") or "").strip()
        station = station[:1].upper() + station[1:]
        day = start.date().isoformat()
        label = f"{fmt_day(day)} {start:%H:%M}–{end:%H:%M} · {club}"
        if dead:
            if rid in pm["hash"]:
                cal = cal or icloud_cal.find_calendar()
                icloud_cal.delete_event(uid, cal)
                pm["hash"].pop(rid, None)
                changes.append(f"🗑 {label}")
            continue
        owner = str(r.get("owner_name") or "").strip()
        games.append({"day": day, "start": start.strftime("%H:%M"), "title": club,
                      "owner": owner, "mine": not owner or owner == me})
        note = []
        if owner and owner != me:
            note.append(f"Бронював: {owner}")
        if r.get("price"):
            note.append(f"Ціна: {r['price']} zł")
        item = {"day": day, "start": start.hour * 60 + start.minute,
                "end": start.hour * 60 + start.minute + int((end - start).total_seconds() // 60),
                "court": f"PTmates{SEP}{station or 'корт'}", "src": "PTmates", "uuid": rid}
        src = {"name": club, "type": "ptmates", "booking_url": f"{PTMATES_URL}/calendar"}
        h = hashlib.sha1(json.dumps([item, club, note], ensure_ascii=False).encode()).hexdigest()
        if (pm["hash"].get(rid) or {}).get("h") == h:
            continue
        cal = cal or icloud_cal.find_calendar()
        icloud_cal.put_event(uid, make_ics(item, src, tz, "\n".join(note)), cal)
        changes.append(("✏️ " if rid in pm["hash"] else "➕ ") + label + (f" (бронював {owner})" if owner and owner != me else ""))
        pm["hash"][rid] = {"h": h, "end": end.isoformat()}
    # ігри, що зникли з PTmates до свого початку (видалені) -> прибираємо з календаря
    for rid in [k for k in pm["hash"] if f"{k}@padel-monitor" not in seen]:
        info = pm["hash"].pop(rid)
        if isinstance(info, dict) and info.get("end", "") > now.isoformat():
            cal = cal or icloud_cal.find_calendar()
            icloud_cal.delete_event(f"{rid}@padel-monitor", cal)
            changes.append("🗑 гру прибрано з PTmates — видалено з календаря")
    pm["jar"] = dict(_PT_JAR)  # новіші cookie від сайту -> на наступний раз
    pm["games"] = games
    save_state(state)
    for c in changes:  # без повідомлень у Telegram: лише в журнал
        print(f"ptmates: {c}")
    print(f"ptmates: майбутніх ігор {len(data['reservations'])}, змін у календарі: {len(changes)}")
    return 0


def cleanup_blonia_duplicates(cal: str, tz: ZoneInfo) -> int:
    """Прибирає майбутні події Błonia зі старими ідентифікаторами (до переходу на blonia-ДАТА-ЧАС).
    Повертає кількість видалених; правильні події одразу перезаписує sync."""
    import icloud_cal
    import re
    today = datetime.now(tz).strftime("%Y%m%d")
    n = 0
    for url, text in icloud_cal.list_events(cal):
        name = url.rsplit("/", 1)[-1]
        if name.startswith("blonia-"):
            continue
        summary = (re.search(r"^SUMMARY:(.*)$", text, re.M) or [None, ""])[1]
        start = (re.search(r"^DTSTART[^:]*:(\d{8})", text, re.M) or [None, ""])[1]
        if "blonia" in _norm(summary.replace("\\", "")) and start >= today:
            icloud_cal.delete_url(url)
            n += 1
            print(f"календар: прибрано дублікат Błonia {start} ({name[:12]}…)")
    return n


def sync_calendar() -> int:
    """Додає в календар iCloud усі ваші майбутні броні (повторний запуск не створює дублікатів)."""
    import icloud_cal
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["timezone"])
    if not icloud_cal.configured():
        print("немає секретів ICLOUD_*")
        return 1
    try:
        found = collect_my_bookings(cfg, tz)
        cal = icloud_cal.find_calendar()
        cleanup_blonia_duplicates(cal, tz)
    except (T4UError, icloud_cal.CalError) as exc:
        print(f"ПОМИЛКА: {exc}")
        tg_send(f"⚠️ Синхронізація календаря не вдалася: {exc}")
        return 1
    try:
        existing = icloud_cal.list_names(cal)
    except icloud_cal.CalError:
        existing = set()
    new_lines, err_lines = [], []
    for item, src, note in found:
        line = f"• {fmt_day(item['day'])} {to_hm(item['start'])}–{to_hm(item['end'] % (24 * 60))} · " \
               f"{src.get('name', item['src'])} · {item['court'].split(SEP, 1)[-1]}"
        uid = cal_uid(item)
        is_new = icloud_cal.event_name(uid) not in existing
        try:
            icloud_cal.put_event(uid, make_ics(item, src, tz, note), cal)
            if is_new:
                new_lines.append(line)
            status = "нова" if is_new else "вже була"
        except icloud_cal.CalError as exc:
            err_lines.append(f"{line} ⚠️ {exc}")
            status = "ПОМИЛКА"
        print(f"{item['day']} {to_hm(item['start'])} {src.get('short')}: {status}")
    print(f"знайдено майбутніх броней: {len(found)}, нових у календарі: {len(new_lines)}, помилок: {len(err_lines)}")
    # у Telegram - лише нове (і помилки), без повного списку щоразу
    if new_lines or err_lines:
        tg_send("\n".join((["📅 Додано в календар:"] + new_lines if new_lines else [])
                          + (["⚠️ Не вдалося додати:"] + err_lines if err_lines else [])))
    return 1 if err_lines else 0


def selftest() -> int:
    """Перевірка логіки на вигаданих даних: нічого не бронює і не надсилає."""
    global do_book, tg_send, tg_edit
    sent: list[str] = []
    booked: list[dict] = []

    def fake_book(item, *_a, **_k):
        booked.append(dict(item))
        item.update(uuid="test", cost=150.0, status="active")
        return True, ""

    def fake_send(text, buttons=None):
        sent.append(text + (f"  {buttons}" if buttons else ""))
        return len(sent)

    do_book, tg_send, tg_edit = fake_book, fake_send, lambda *a, **k: None
    os.environ.setdefault("TENIS4U_LOGIN", "test")
    os.environ.setdefault("TWOJTENIS_LOGIN", "test")
    os.environ["PADEL_SELFTEST"] = "1"
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    cfg["booking"]["priority"] = ["Błonia", "PadelHouse", "Fame"]
    tz = ZoneInfo(cfg["timezone"])
    now = datetime(2026, 11, 20, 12, 0, tzinfo=tz)  # пт
    sources = {s["short"]: s for s in cfg["sources"]}
    H = 60
    blocks = [
        {"day": "2026-11-23", "court": "Fame · Padel hala", "start": 18 * H, "end": 20 * H},       # пн, раніше, але
        {"day": "2026-11-23", "court": "PadelHouse · Padel 1", "start": 19 * H, "end": 21 * H},    # пріоритет у Padel House
        {"day": "2026-11-20", "court": "Fame · Padel hala", "start": 20 * H, "end": 21 * H + 30},  # 8 год -> питати, 1.5 год
        {"day": "2026-11-24", "court": "Błonia · Padel 1", "start": 18 * H, "end": 20 * H},        # twojtenis, авто
        {"day": "2026-11-25", "court": "PadelHouse · Padel 2", "start": 20 * H, "end": 23 * H},    # лише цілі години -> 20-22
        {"day": "2026-11-26", "court": "Błonia · Padel 1", "start": 18 * H, "end": 19 * H},        # гра з двох кортів:
        {"day": "2026-11-26", "court": "Błonia · Padel 2", "start": 19 * H, "end": 20 * H},        #   P1 18-19, P2 19-20
        {"day": "2026-11-27", "court": "Błonia · Padel 3", "start": 20 * H + 30, "end": 23 * H},   # 2 год лишили б 30 хв -> 1.5
        {"day": "2026-11-28", "court": "Fame · Padel hala", "start": 18 * H, "end": 21 * H},       # субота - не бронюємо
    ]
    state: dict = {"free": {f"{bl['day']}|{to_hm(t)}|{bl['court']}": "x" for bl in blocks
                            for t in range(bl["start"], bl["end"], 30)}}
    quiet = process(blocks, cfg, state, now, tz, sources, {})
    got = {x["day"]: (x["start"], x["end"], [s["court"] for s in segments_of(x)]) for x in booked}
    assert sorted(got) == ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"], got
    assert got["2026-11-23"] == (19 * H, 21 * H, ["PadelHouse · Padel 1"]), got
    assert got["2026-11-24"][2] == ["Błonia · Padel 1"], got
    assert got["2026-11-25"][:2] == (20 * H, 22 * H), got
    assert got["2026-11-26"] == (18 * H, 20 * H, ["Błonia · Padel 1", "Błonia · Padel 2"]), got
    assert got["2026-11-27"][:2] == (20 * H + 30, 22 * H), got  # як 03.12: 20:30-22:30 -> 20:30-22:00
    offer = list(state["booking"]["offers"].values())[0]
    assert (offer["day"], offer["end"]) == ("2026-11-20", 21 * H + 30), offer
    assert quiet == {"2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"}, quiet
    assert "Padel 1 18:00–19:00 → Padel 2 19:00–20:00" in describe(booked[3], sources)
    # повторний запуск нічого нового не робить
    n = len(sent)
    process(blocks, cfg, state, now, tz, sources, {})
    assert len(sent) == n and len(booked) == 5
    ics = make_ics({"day": "2026-11-23", "start": 18 * H, "end": 20 * H, "court": "Fame · Padel hala",
                    "src": "Fame", "uuid": "abc"}, sources["Fame"], tz, "Ціна: 150 zł").decode("utf-8")
    assert "DTSTART:20261123T170000Z" in ics and "DTEND:20261123T190000Z" in ics, ics  # 18:00 Варшава = 17:00 UTC
    assert "SUMMARY:Падел · Fame Sport Club · Padel hala" in ics and "TRIGGER:-PT2H" in ics, ics

    # пріоритети і чужі ігри: 30.11 є автобронь у Fame, звільнилась Błonia -> Błonia бронюється, Fame скасовується;
    # 01.12 у вас гра, яку бронював хтось інший -> лише пропозиція; 02.12 ваша власна гра -> нічого
    global client_for
    cancelled: list[str] = []

    class FakeClient:
        def login(self, *a, **k):
            pass

        def cancel(self, u):
            cancelled.append(u)

    client_for = lambda _src: FakeClient()  # noqa: E731
    booked.clear()
    sent.clear()
    old = {"id": "x1", "day": "2026-11-30", "start": 18 * H, "end": 20 * H, "court": "Fame · Padel hala",
           "src": "Fame", "uuid": "u1", "auto": True, "status": "active"}
    blocks2 = [
        {"day": "2026-11-30", "court": "Błonia · Padel 2", "start": 19 * H, "end": 21 * H},
        {"day": "2026-11-30", "court": "PadelHouse · Padel 1", "start": 18 * H, "end": 20 * H},
        {"day": "2026-12-01", "court": "Fame · Padel hala", "start": 18 * H, "end": 20 * H},
        {"day": "2026-12-02", "court": "Fame · Padel hala", "start": 18 * H, "end": 20 * H},
    ]
    state2: dict = {"free": {f"{bl['day']}|{to_hm(t)}|{bl['court']}": "x" for bl in blocks2
                             for t in range(bl["start"], bl["end"], 30)},
                    "booking": {"bookings": [old], "seq": 100},
                    "ptmates": {"games": [{"day": "2026-12-01", "start": "21:00", "owner": "Олег", "mine": False},
                                          {"day": "2026-12-02", "start": "21:00", "owner": "", "mine": True}]}}
    quiet2 = process(blocks2, cfg, state2, now, tz, sources, {})
    assert [(x["day"], x["src"]) for x in booked] == [("2026-11-30", "Błonia")], booked
    assert cancelled == ["u1"] and old["status"] == "replaced", (cancelled, old)
    assert "2026-11-30|1080|" not in "".join(state2["booking"].get("failed", [])), state2["booking"]["failed"]
    offers2 = list(state2["booking"]["offers"].values())
    assert [(o["day"], o.get("force")) for o in offers2] == [("2026-12-01", True)], offers2
    assert "бронював Олег" in sent[-1], sent
    assert quiet2 >= {"2026-11-30", "2026-12-01", "2026-12-02"}, quiet2
    assert any("Замість попередньої броні" in s for s in sent), sent
    # повторно: Błonia вже найвищий пріоритет -> нічого нового
    n = len(booked)
    process(blocks2, cfg, state2, now, tz, sources, {})
    assert len(booked) == n
    print("\n---\n".join(sent))
    print("selftest OK")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "poll":
        poll(int(sys.argv[2]) if len(sys.argv) > 2 else 60)
    elif cmd == "check":
        sys.exit(check())
    elif cmd == "selftest":
        sys.exit(selftest())
    elif cmd == "book":  # ручне тестове бронювання: book <short> "<корт>" YYYY-MM-DD HH:MM HH:MM
        _cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        _short, _court, _day, _st, _en = sys.argv[2:7]
        _src = next(s for s in _cfg["sources"] if s["short"] == _short)
        _c = client_for(_src)
        try:
            _c.login()
            if isinstance(_c, Twojtenis):
                _club = _c._req("GET", f"{_c.api}/Clubs/{_c.club}")
                _loc = next(l for l in _club["locations"] if l["name"].strip().lower() == _court.strip().lower())
                _res = _c.book(_loc["id"], _loc["name"], _day, f"{_st}:00", f"{_en}:00")
            else:
                raise T4UError("ручне тестове бронювання зроблене лише для twojtenis")
        except T4UError as exc:
            print(f"{_short}: ПОМИЛКА бронювання: {exc}")
            tg_send(f"⚠️ Тестове бронювання не вдалося\n{_src['name']} · {_court}\n{fmt_day(_day)} {_st}–{_en}\nПричина: {exc}")
            sys.exit(1)
        _bid = _res.get("id")
        print(f"{_short}: ЗАБРОНЬОВАНО id={_bid} ціна={_res.get('_cost')} cancelUntil={_res.get('cancelUntil')}")
        _cu = f"\nСкасувати можна до: {_res.get('cancelUntil')}" if _res.get("cancelUntil") else ""
        tg_send(f"✅ Тестова бронь\n{_src['name']} · {_court}\n{fmt_day(_day)} {_st}–{_en}\n"
                f"Ціна: {_res.get('_cost')} zł (оплата в клубі){_cu}\n{my_url(_src)}")
        _h = lambda s: int(s[:2]) * 60 + int(s[3:5])  # noqa: E731
        send_calendar({"day": _day, "start": _h(_st), "end": _h(_en), "court": f"{_short}{SEP}{_court}",
                       "src": _short, "uuid": _bid}, _src, ZoneInfo(_cfg["timezone"]),
                      f"Ціна: {_res.get('_cost')} zł (оплата в клубі){_cu}")
    elif cmd == "tt-prepare":  # 23:58: план гри на новий день Błonia + вхід заздалегідь
        sys.exit(midnight_prepare())
    elif cmd == "tt-fire":  # 00:00:00: одразу бронюємо підготовлене
        sys.exit(midnight_fire())
    elif cmd == "tt-warm":  # перед опівніччю: вхід у twojtenis заздалегідь (токен у тимчасовому файлі запуску)
        _cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        _src = next((s for s in _cfg["sources"] if s.get("type") == "twojtenis" and s.get("enabled", True)), None)
        if _src and os.environ.get("TWOJTENIS_LOGIN") and _src["short"] in (_cfg.get("booking") or {}).get("sources", []):
            try:
                Twojtenis(_src).login(fresh=True)
                print("twojtenis: вхід заздалегідь OK")
            except T4UError as exc:
                print(f"twojtenis: вхід заздалегідь не вдався: {exc}")
    elif cmd == "cash":  # ваші майбутні броні tenis4u «до оплати» -> оплата готівкою
        _cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        _src = next(s for s in _cfg["sources"] if s.get("type") == "tenis4u")
        _c = Tenis4u(_src)
        _c.login()
        _now = datetime.now(ZoneInfo(_cfg["timezone"])).strftime("%Y-%m-%dT%H:%M")
        _n = 0
        for _p, _it in _c.my_reservations():
            _st = str(_it.get("start_time") or "")[:16]
            _pay = str(_it.get("my_payment_status") or "").upper()
            print(f"{_st} {_it.get('court_name')} статус={_it.get('status')} оплата={_pay or '-'} роль={_it.get('my_role')}")
            if _st > _now and needs_cash(_it) and _it.get("public_uuid"):
                try:
                    _r = _c.pay_cash(_it["public_uuid"])
                    _online = isinstance(_r, dict) and (_r.get("payment") or {}).get("redirect_url")
                    print(f"  -> {'клуб повернув онлайн-оплату!' if _online else 'готівка'}")
                    _n += 0 if _online else 1
                except T4UError as exc:
                    print(f"  -> ПОМИЛКА {exc}")
        tg_send(f"💵 Оплату готівкою обрано для {_n} броней у tenis4u." if _n else "💵 Броней «до оплати» не знайдено.")
    elif cmd == "sync":  # усі ваші майбутні броні -> календар iCloud
        sys.exit(sync_calendar())
    elif cmd == "ptmates-sync":  # ігри з PTmates -> календар iCloud
        sys.exit(ptmates_sync())
    elif cmd == "ptmates-check":  # чи діє кука із секрету PTMATES_COOKIE (значення не друкуються)
        _PT_JAR.clear()
        _PT_JAR.update(_parse_cookie_header(os.environ.get("PTMATES_COOKIE", "")))
        print(f"кука з секрету: назви {sorted(_PT_JAR)}")

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        _req = urllib.request.Request(f"{PTMATES_URL}/api/calendar/bootstrap", headers={
            "Cookie": _pt_cookie(), "Accept": "application/json", "User-Agent": "padel-slot-monitor/1.0"})
        try:
            _resp = urllib.request.build_opener(_NoRedirect).open(_req, timeout=60)
            _code, _hdrs = _resp.status, _resp.headers
        except urllib.error.HTTPError as _exc:
            _code, _hdrs = _exc.code, _exc.headers
        print(f"bootstrap: HTTP {_code}")
        for _sc in _hdrs.get_all("Set-Cookie") or []:  # лише назва і атрибути (термін дії), без значення
            _name = _sc.split("=", 1)[0]
            print(f"Set-Cookie {_name}: {';'.join(_sc.split(';')[1:]).strip()}")
    elif cmd == "ics":  # лише файл календаря для вже існуючої броні: ics <short> "<корт>" YYYY-MM-DD HH:MM HH:MM
        _cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        _short, _court, _day, _st, _en = sys.argv[2:7]
        _src = next(s for s in _cfg["sources"] if s["short"] == _short)
        _h = lambda s: int(s[:2]) * 60 + int(s[3:5])  # noqa: E731
        send_calendar({"day": _day, "start": _h(_st), "end": _h(_en), "court": f"{_short}{SEP}{_court}",
                       "src": _short, "uuid": (sys.argv[7] if len(sys.argv) > 7 and sys.argv[7] else None)},
                      _src, ZoneInfo(_cfg["timezone"]))
        print("подію календаря надіслано")
    elif cmd == "probe":  # діагностика запиту бронювання twojtenis (дата в минулому, бронь не створюється)
        _cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        _src = next(s for s in _cfg["sources"] if s.get("type") == "twojtenis")
        _c = Twojtenis(_src)
        _c.login()
        _club = _c._req("GET", f"{_c.api}/Clubs/{_c.club}")
        _loc = next(l for l in _club["locations"] if l.get("type") == _src["court_type"])
        print(f"{_src['short']} probe: {_c.probe(_loc['id'], _loc['name'])}")
    else:
        print(__doc__)
