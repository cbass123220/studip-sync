#!/usr/bin/env python3
"""Stud.IP Braunschweig: read-only server access, append-only study downloads.

Python >= 3.10; pip install playwright requests beautifulsoup4
Default: keep the authenticated browser open and synchronize every hour.
No passwords, cookie exports, browser traces, or login HTML are written by this script.
Session cookies/local storage live in the existing Chromium profile.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import time
import unicodedata
import uuid
from collections import deque
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit, unquote

import requests
from bs4 import BeautifulSoup
from sync_core import (now, safe_name, identified_dir, sha256_file, guarded_path,
                       publish_new, State, single_instance, ContentStore)

BASE = "https://studip.tu-braunschweig.de/"
COURSES_URL = urljoin(BASE, "dispatch.php/my_courses")
HEX_ID = r"[a-fA-F0-9]{32}"
LOG = logging.getLogger("studip_sync")
VERSION = "2.2"


class LoginRequired(RuntimeError):
    pass


class ExternalDownload(RuntimeError):
    """An external file/link is separate from the Stud.IP login session."""


def is_auth_url(url):
    return bool(re.search(r"/(?:login(?:\.php)?|shib_login(?:\.php)?|saml|sso|shibboleth\.sso|idp/profile)(?:/|$)",
                          urlsplit(url).path, re.I))


def folder_label(name):
    # Icon-only links often expose 'Ordner Literatur öffnen' as their title.
    name = re.sub(r"\s+", " ", name).strip()
    return re.sub(r"^Ordner\s+(.+?)\s+öffnen$", r"\1", name, flags=re.I).strip(' "„“')


def excluded_folder(name, exclusions):
    return folder_label(name).casefold() in {folder_label(n).casefold() for n in exclusions}




def same_origin(url):
    p, b = urlsplit(url), urlsplit(BASE)
    return p.scheme == b.scheme and p.netloc.lower() == b.netloc.lower()






def with_cid(url, cid):
    p = urlsplit(url)
    q = parse_qs(p.query, keep_blank_values=True)
    q["cid"] = [cid]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q, doseq=True), ""))


def all_files_url(cid):
    # Course-list badges can link to flat?select=new. Those badges must never
    # restrict the sync to unread files; always open the complete root area.
    return urljoin(BASE, "dispatch.php/course/go") + "?" + urlencode({
        "to": cid, "redirect_to": "dispatch.php/course/files"
    })


def course_id(url):
    p = urlsplit(url)
    q = parse_qs(p.query)
    candidate = q.get("to", [""])[0] if p.path.endswith("/course/go") else q.get("cid", [""])[0]
    return candidate.lower() if re.fullmatch(HEX_ID, candidate) else None


def folder_id(url):
    match = re.search(r"/dispatch\.php/(?:course/)?files/index/(" + HEX_ID + r")(?:/|$)", urlsplit(url).path)
    return match.group(1).lower() if match else None


def file_id(url):
    p = urlsplit(url)
    match = re.search(r"/dispatch\.php/file/(?:details|download)/(" + HEX_ID + r")(?:/|$)", p.path)
    if match:
        return match.group(1).lower()
    q = parse_qs(p.query)
    if p.path.endswith("/sendfile.php") and q.get("file_id"):
        return q["file_id"][0]
    match = re.search(r"/download/(?:normal|force_download)/[0-9]+/([^/]+)/", p.path)
    return unquote(match.group(1)) if match else None


def is_download(url):
    p = urlsplit(url)
    return (p.path.endswith("/sendfile.php") and bool(parse_qs(p.query).get("file_id"))) or bool(
        re.search(r"/dispatch\.php/file/download/" + HEX_ID, p.path)
        or re.search(r"/download/(?:normal|force_download)/[0-9]+/", p.path)
    )


@dataclass
class RemoteFile:
    identity: str
    name: str
    download: str | None
    details: str | None


def anchor_name(a):
    # Do not include decorative icon alt texts or relative timestamps.
    return a.get_text(" ", strip=True) or a.get("title", "").strip()


def parse_courses(html, page_url):
    found = {}
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.select("main table, #layout_content table"):
        caption = table.find("caption")
        semester = caption.get_text(" ", strip=True) if caption else "Veranstaltungen"
        for row in table.select("tbody tr"):
            for a in row.select("a[href]"):
                u = urljoin(page_url, a["href"])
                cid, name = course_id(u), anchor_name(a)
                if not same_origin(u) or not cid or not name:
                    continue
                if "/course/go" not in urlsplit(u).path or "redirect_to" in parse_qs(urlsplit(u).query):
                    continue
                found[cid] = {"name": name, "semester": semester, "files_url": None}
                for fa in row.select("a[href]"):
                    fu = urljoin(page_url, fa["href"])
                    if same_origin(fu) and re.search(r"(?:dispatch\.php/)?course/files(?:/|$|\?)", unquote(fu)):
                        found[cid]["files_url"] = all_files_url(cid)
                        break
                break
    return found


def parse_listing(html, page_url):
    """Only file-area table rows; navigation/breadcrumbs never become children."""
    soup = BeautifulSoup(html, "html.parser")
    main = soup.select_one("main, #layout_content, #content") or soup
    files, folders = {}, {}
    for row in main.select("table tbody tr, table > tr"):
        anchors = [(a, urljoin(page_url, a["href"])) for a in row.select("a[href]")]
        anchors = [(a, u) for a, u in anchors if same_origin(u)]
        # IMPORTANT: Stud.IP's Info action uses file/details/<id> for folders
        # too. Recognize directory navigation BEFORE classifying file actions.
        child = next(((a, u, folder_id(u)) for a, u in anchors if folder_id(u)), None)
        if child:
            a, u, fid = child
            folders[fid] = (anchor_name(a) or "Ordner", u)
            continue
        details = [(a, u) for a, u in anchors if re.search(r"/file/details/" + HEX_ID, urlsplit(u).path)]
        downloads = [(a, u) for a, u in anchors if is_download(u)]
        if details or downloads:
            primary = details[0] if details else downloads[0]
            identity = file_id(primary[1])
            if identity:
                # Prefer the visible filename, not an action-menu label 'Download'.
                name = anchor_name(primary[0])
                action_names = {"download", "herunterladen", "details", "info", "information", "informationen"}
                if not name or name.lower() in action_names:
                    candidates = [anchor_name(a) for a, u in downloads if anchor_name(a).lower() not in action_names]
                    name = next((n for n in candidates if n), "Datei_" + identity)
                files[identity] = RemoteFile(identity, name, downloads[0][1] if downloads else None,
                                              details[0][1] if details else None)
            continue
    # Several server versions use a pager. Never follow action-menu URLs.
    pages = []
    for a in main.select('.pagination a[href], .paging a[href], a[rel="next"]'):
        u = urljoin(page_url, a["href"])
        if same_origin(u) and "/course/files/" in urlsplit(u).path:
            pages.append(u)
    return list(files.values()), folders, pages












class Sync:
    def __init__(self, context, args, state, content_store=None, public_tick=None):
        self.context, self.args, self.state = context, args, state
        self.content_store, self.public_tick = content_store, public_tick
        self.page = context.pages[0] if context.pages else context.new_page()
        self.page.set_default_timeout(20000)
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": self.page.evaluate("navigator.userAgent")})
        self.counts = {}

    def pause(self, seconds):
        # Pump Playwright events while idle, including manual login actions.
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            tick = getattr(self, "public_tick", None)
            if tick:
                tick()
            self.page.wait_for_timeout(min(1000, max(1, (end - time.monotonic()) * 1000)))

    def logged_in(self):
        if not same_origin(self.page.url):
            return False
        return bool(self.page.locator('button[aria-label*="Profilmenü"], a[href*="logout"], #profile-menu').count()
                    or re.search(r"Sie sind angemeldet als", self.page.locator("body").inner_text()))

    def login(self):
        self.page.goto(COURSES_URL, wait_until="domcontentloaded", timeout=60000)
        if not self.logged_in():
            LOG.warning("Anmeldung nötig: bitte im geöffneten Browser selbst anmelden. Kein Passwort im Skript eingeben/speichern.")
            deadline = time.monotonic() + self.args.login_timeout
            while time.monotonic() < deadline:
                if self.logged_in():
                    break
                self.pause(2)
            else:
                raise LoginRequired("Anmeldung noch nicht abgeschlossen. Nächster Versuch im nächsten Durchlauf.")
            self.page.goto(COURSES_URL, wait_until="domcontentloaded", timeout=60000)
        self.refresh_cookies()

    def refresh_cookies(self):
        self.http.cookies.clear()
        for c in self.context.cookies([BASE]):
            self.http.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"], secure=c["secure"])

    def navigate(self, url):
        if not same_origin(url):
            raise ValueError("Navigation außerhalb von Stud.IP abgewiesen")
        response = self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        if not self.logged_in():
            raise LoginRequired("Stud.IP-Sitzung abgelaufen")
        if response and response.status >= 400:
            raise RuntimeError(f"Stud.IP-Seite meldet HTTP {response.status}")
        # Wait briefly for client-rendered file/course tables; do not require
        # networkidle (background requests on Stud.IP may never become idle).
        try:
            self.page.locator("main, #layout_content").first.wait_for(timeout=10000)
            self.page.locator('table, .messagebox, .messagebox_info, .empty-state').first.wait_for(timeout=10000)
        except Exception:
            pass
        self.pause(0.5)
        return self.page.content(), self.page.url

    def discover_courses(self):
        found = {}

        def collect():
            found.update(parse_courses(self.page.content(), self.page.url))

        self.navigate(COURSES_URL)
        collect()
        # Locate the actual semester filter by its options, independent of id/name.
        selector = None
        options, original = [], None
        for s in self.page.locator("select").all():
            opts = s.locator("option").evaluate_all("els => els.map(e => ({value:e.value, text:e.textContent.trim(), selected:e.selected}))")
            if any("Aktuelles Semester" in o["text"] for o in opts):
                selector = s
                options = opts
                original = next((o["value"] for o in opts if o["selected"]), None)
                break
        all_option = next((o for o in options if re.search(r"alle.*semester", o["text"], re.I)), None)
        selected = [all_option] if all_option else [o for o in options if re.match(r"^(WiSe|SoSe)\s+\d{4}", o["text"])]
        if not selector:
            raise RuntimeError("Semesterfilter nicht erkannt; vollständiger Kursabgleich kann nicht bestätigt werden.")
        if not selected:
            raise RuntimeError("Keine einzelnen Semester/Alle-Semester-Option erkannt; bitte Kursfilter prüfen.")
        try:
            for option in selected:
                selector.select_option(option["value"])
                self.pause(0.8)
                # A normal Stud.IP semester change navigates via a form.
                self.page.wait_for_load_state("domcontentloaded")
                if not self.logged_in():
                    raise LoginRequired("Stud.IP-Sitzung bei Kurssuche abgelaufen")
                collect()
        finally:
            if original is not None and not self.page.is_closed() and self.logged_in():
                try:
                    selector.select_option(original)
                    self.pause(0.5)
                except Exception:
                    LOG.warning("Semesterfilter konnte nicht zurückgestellt werden.")
        if not found:
            raise RuntimeError("Keine Veranstaltungen erkannt; bitte Kursliste/Anmeldung prüfen.")
        LOG.info("%d Veranstaltungen in allen angebotenen Semestern gefunden", len(found))
        self.refresh_cookies()
        return found

    def request(self, url, headers):
        if not same_origin(url):
            raise ExternalDownload("Externer Link; Stud.IP-Anmeldedaten werden nicht weitergegeben")
        current = url
        for _ in range(8):
            self.pause(self.args.delay)
            r = self.http.get(current, headers=headers, stream=True, allow_redirects=False, timeout=(15, 60))
            if r.status_code in {301, 302, 303, 307, 308}:
                location = r.headers.get("Location")
                r.close()
                if not location:
                    raise RuntimeError("Weiterleitung ohne Zieladresse")
                current = urljoin(current, location)
                if is_auth_url(current):
                    raise LoginRequired("Download verlangt erneute Anmeldung")
                if not same_origin(current):
                    # Do not log paths/queries: signed URLs can contain tokens.
                    raise ExternalDownload("Externer Link auf " + (urlsplit(current).hostname or "eine andere Quelle"))
                continue
            if r.status_code == 401:
                r.close()
                raise LoginRequired("Download verlangt erneute Anmeldung")
            return r
        raise RuntimeError("Zu viele Download-Weiterleitungen")

    def resolve_download(self, remote):
        if remote.download:
            return remote.download
        if not remote.details:
            raise RuntimeError("Kein Downloadlink vorhanden")
        html, u = self.navigate(remote.details)
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select("a[href]"):
            target = urljoin(u, a["href"])
            if same_origin(target) and is_download(target):
                self.refresh_cookies()
                return target
        raise RuntimeError("Kein lokaler Dateidownload; evtl. externer Link oder gesperrte Datei")

    def download(self, cid, relative_dir, remote):
        key = cid + ":" + remote.identity
        previous = self.state.data["files"].get(key, {})
        expected = guarded_path(self.args.dest, previous["path"]) if previous.get("path") else None
        local_ok = bool(expected and expected.is_file() and sha256_file(expected) == previous.get("sha256"))
        # Moving/renaming a remote file creates a new local copy; old path stays.
        same_location = bool(expected and previous.get("remote_name") == remote.name and (
            previous.get("logical_dir") == str(relative_dir) if previous.get("shared") else
            expected.parent == guarded_path(self.args.dest, relative_dir)))
        source_url = urljoin(BASE, "dispatch.php/file/details/") + remote.identity + "?" + urlencode({"cid": cid})
        store = getattr(self, "content_store", None)
        headers = {"Referer": with_cid(urljoin(BASE, "dispatch.php/course/files"), cid)}
        try:
            verified = datetime.fromisoformat(previous.get("content_verified_at") or previous.get("downloaded_at") or "")
            verify_due = (datetime.now(timezone.utc) - verified).total_seconds() >= 86400
        except (ValueError, TypeError):
            verify_due = True
        if local_ok and same_location and not verify_due:
            if previous.get("etag"):
                headers["If-None-Match"] = previous["etag"]
            if previous.get("last_modified"):
                headers["If-Modified-Since"] = previous["last_modified"]
        url = self.resolve_download(remote)
        response = self.request(url, headers)
        directory = guarded_path(self.args.dest, relative_dir)
        directory.mkdir(parents=True, exist_ok=True)
        temp = directory / (".studip-part-" + uuid.uuid4().hex)
        try:
            if response.status_code == 304:
                if not local_ok or not same_location or verify_due:
                    raise RuntimeError("Unerwartetes HTTP 304 ohne passende bedingte Anfrage")
                previous["last_seen"] = now()
                if store and expected.suffix.lower() == ".pdf":
                    store.register(expected, previous["sha256"], source_url)
                self.counts["unverändert"] += 1
                return
            if response.status_code != 200:
                raise RuntimeError(f"Download meldet HTTP {response.status_code}")
            ctype = response.headers.get("Content-Type", "").lower()
            disposition = response.headers.get("Content-Disposition", "")
            h = hashlib.sha256()
            size, first = 0, b""
            with temp.open("xb") as f:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    if not first:
                        first = chunk[:8192].lower()
                        is_html = "text/html" in ctype or first.lstrip().startswith((b"<!doctype html", b"<html"))
                        login_html = is_html and any(token in first for token in (
                            b'type="password"', b"type='password'", b"shibboleth", b"samlrequest", b"login-form"))
                        if login_html:
                            raise LoginRequired("Loginseite statt Datei erhalten")
                        if is_html and "attachment" not in disposition.lower() and Path(remote.name).suffix.lower() not in {".html", ".htm"}:
                            raise RuntimeError("HTML-Seite statt Datei erhalten; Download nicht gespeichert")
                        if Path(remote.name).suffix.lower() == ".pdf" and b"%pdf-" not in chunk[:1024].lower():
                            raise RuntimeError("PDF-Kennung fehlt; Antwort nicht gespeichert")
                    h.update(chunk)
                    f.write(chunk)
                    size += len(chunk)
                f.flush()
                os.fsync(f.fileno())
            length = response.headers.get("Content-Length")
            if length and not response.headers.get("Content-Encoding") and size != int(length):
                raise RuntimeError("Download unvollständig; vorhandene Dateien bleiben unverändert")
            digest = h.hexdigest()
            shared = False
            if local_ok and same_location and digest == previous.get("sha256"):
                target, created = expected, False
                if store and target.suffix.lower() == ".pdf":
                    store.register(target, digest, source_url)
                shared = previous.get("shared", False)
            elif store and remote.name.lower().endswith(".pdf"):
                target, created, shared = store.place_pdf(temp, directory, remote.name, digest, source_url)
            else:
                target, created = publish_new(temp, directory, remote.name, digest)
            record = {
                "remote_name": remote.name, "path": str(target.relative_to(self.args.dest)),
                "sha256": digest, "bytes": size, "etag": response.headers.get("ETag"),
                "last_modified": response.headers.get("Last-Modified"), "last_seen": now(), "content_verified_at": now(),
                "downloaded_at": now() if created else previous.get("downloaded_at", now()),
                "source": source_url, "shared": shared, "logical_dir": str(relative_dir),
            }
            self.state.data["files"][key] = record
            self.state.save()
            action = "aktualisiert" if previous and created else "neu" if created else "unverändert"
            self.counts[action] += 1
            if created:
                LOG.info("%s: %s | Quelle: %s", action.upper(), target.relative_to(self.args.dest), source_url)
            elif shared and not previous:
                LOG.info("GEMEINSAME PDF: %s | Quelle: %s", target.relative_to(self.args.dest), source_url)
        finally:
            response.close()
            temp.unlink(missing_ok=True)  # Unique incomplete download only.

    def sync_course(self, cid, course):
        records = self.state.data["courses"]
        if cid not in records:
            records[cid] = {"path": str(Path(safe_name(course["semester"], 35)) / identified_dir(course["name"], cid))}
        records[cid].update({"name": course["name"], "semester": course["semester"], "last_seen": now()})
        relative = Path(records[cid]["path"])
        guarded_path(self.args.dest, relative).mkdir(parents=True, exist_ok=True)
        LOG.info("Veranstaltung: %s", course["name"])
        if not course.get("files_url"):
            LOG.info("Kein Dateibereich in der Kursübersicht angeboten")
            return
        queue = deque([(course["files_url"], relative, 0)])
        visited, seen_files = set(), set()
        while queue:
            url, rel, depth = queue.popleft()
            if depth > 80:
                raise RuntimeError("Ungewöhnlich tiefe Ordnerstruktur; bitte prüfen")
            fid = folder_id(url)
            page_key = (fid or "root", urlsplit(url).query)
            if page_key in visited:
                continue
            visited.add(page_key)
            html, final_url = self.navigate(with_cid(url, cid))
            actual_fid = folder_id(final_url)
            if actual_fid:
                self.state.data["folders"].setdefault(cid + ":" + actual_fid, {"path": str(rel)})
            files, folders, pages = parse_listing(html, final_url)
            # Root folder appears in some views as a breadcrumb/table entry.
            if actual_fid:
                folders.pop(actual_fid, None)
            LOG.info("Ordner: %s (%d Dateien, %d Unterordner)", rel, len(files), len(folders))
            self.refresh_cookies()
            for remote in files:
                seen_key = (remote.identity, str(rel))
                if seen_key in seen_files:
                    continue
                seen_files.add(seen_key)
                login_refreshed = False
                for attempt in range(3):
                    try:
                        self.download(cid, rel, remote)
                        break
                    except ExternalDownload as exc:
                        self.counts["externe Links ausgelassen"] = self.counts.get("externe Links ausgelassen", 0) + 1
                        LOG.warning("Externer Link ausgelassen: %s (%s)", remote.name, exc)
                        break
                    except LoginRequired:
                        LOG.warning("Anmeldung beim Download erforderlich: %s", remote.name)
                        if not login_refreshed and attempt < 2:
                            # Verify browser login immediately and reimport cookies.
                            # If expired, login() opens the login and waits for the user.
                            self.login()
                            login_refreshed = True
                            continue
                        LOG.error("Datei verlangt trotz erneuerter Sitzung eine Anmeldung: %s; übriger Abgleich läuft weiter.", remote.name)
                        self.counts["fehler"] += 1
                        break
                    except (requests.RequestException, OSError, RuntimeError, ValueError) as exc:
                        if attempt == 2:
                            # Do not log request exceptions/URLs: they may contain session ids.
                            reason = str(exc) if type(exc) in (RuntimeError, ValueError) else type(exc).__name__
                            LOG.error("Datei nicht synchronisiert: %s (%s)", remote.name, reason)
                            self.counts["fehler"] += 1
                        else:
                            self.pause(2 ** (attempt + 1))
            for child_id, (name, child_url) in folders.items():
                if excluded_folder(name, getattr(self.args, "exclude_folder", ["Literatur"])):
                    self.counts["Ordner ausgelassen"] = self.counts.get("Ordner ausgelassen", 0) + 1
                    LOG.info("Ordner bewusst ausgelassen (einschließlich Unterordnern): %s", folder_label(name))
                    continue
                fk = cid + ":" + child_id
                if fk not in self.state.data["folders"]:
                    self.state.data["folders"][fk] = {"path": str(rel / identified_dir(name, child_id))}
                child_rel = Path(self.state.data["folders"][fk]["path"])
                guarded_path(self.args.dest, child_rel).mkdir(parents=True, exist_ok=True)
                queue.append((child_url, child_rel, depth + 1))
            for next_url in pages:
                queue.append((next_url, rel, depth))
        if not seen_files:
            LOG.info("Keine herunterladbaren Dateien erkannt (leer/gesperrt/anderes Layout).")
        self.state.save()

    def run(self):
        self.counts = dict.fromkeys(("neu", "aktualisiert", "unverändert", "fehler"), 0)
        self.login()
        courses = self.discover_courses()
        for cid, course in courses.items():
            try:
                self.sync_course(cid, course)
            except LoginRequired:
                raise
            except Exception as exc:
                self.counts["fehler"] += 1
                LOG.error("Veranstaltung unvollständig: %s (%s)", course["name"], type(exc).__name__)
        self.state.data["last_run"] = now()
        self.state.data["last_counts"] = self.counts
        self.state.save()
        LOG.info("%s: %s", "Durchlauf mit Fehlern beendet" if self.counts["fehler"] else "Fertig",
                 ", ".join(f"{v} {k}" for k, v in self.counts.items()))
        return 2 if self.counts["fehler"] else 0


def disable_password_saving(profile):
    """Set preferences only before launching this dedicated, closed profile.

    Never inspect Login Data or existing passwords. Browser session state is
    preserved. The profile must not be used by another process during startup.
    """
    prefs = profile / "Default" / "Preferences"
    prefs.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(prefs.read_text(encoding="utf-8")) if prefs.exists() else {}
    data["credentials_enable_service"] = False
    data.setdefault("profile", {})["password_manager_enabled"] = False
    temp = prefs.with_name("Preferences.studip-" + uuid.uuid4().hex)
    try:
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, prefs)
    finally:
        temp.unlink(missing_ok=True)


def arguments():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dest", type=Path, default=Path(r"C:\Studium"))
    p.add_argument("--profile", type=Path, default=Path(r"C:\StudIP-Sync\Browser-Profil"))
    p.add_argument("--state", type=Path, default=Path(r"C:\StudIP-Sync\sync-state.json"))
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--once", action="store_true", help="Ein Durchlauf, danach Browser schließen")
    modes.add_argument("--watch", action="store_true", help="Browser offen lassen; stündlich synchronisieren (Standard)")
    p.add_argument("--interval", type=int, default=None, help="Sekunden zwischen Durchlaufstarts; Standard aus sources.json, mindestens 3600")
    p.add_argument("--login-timeout", type=int, default=600, help="Wartezeit für manuelle Anmeldung in Sekunden")
    p.add_argument("--delay", type=float, default=0.35, help="Pause zwischen Downloads, mindestens 0.1 Sekunden")
    p.add_argument("--exclude-folder", action="append", default=["Literatur"],
                   help="Ordnername samt Unterordnern ausschließen; Literatur ist standardmäßig ausgeschlossen")
    p.add_argument("--config", type=Path, default=Path(__file__).with_name("sources.json"), help="Zentrale Konfiguration öffentlicher Quellen")
    p.add_argument("--public-only", action="store_true", help="Nur öffentliche Quellen; kein Browser und keine Stud.IP-Anmeldung nötig")
    p.add_argument("--publish-only", action="store_true", help="Vorhandene verwaltete Dateien einmalig ins private Material-Repository übertragen")
    p.add_argument("--extract-only", action="store_true", help="Vorhandene lokale Dokumente konvertieren; kein Browser, Download oder Upload")
    args = p.parse_args()
    if sum((args.publish_only, args.public_only, args.extract_only)) > 1:
        p.error("--publish-only, --public-only und --extract-only nicht zusammen verwenden")
    if args.interval is not None and args.interval < 3600 or args.login_timeout < 0 or args.delay < 0.1:
        p.error("Intervall mindestens 3600, Login-Wartezeit nicht negativ, Downloadpause mindestens 0.1")
    args.interval_explicit = args.interval is not None
    args.interval = args.interval or 3600
    for attr in ("dest", "profile", "state", "config"):
        value = getattr(args, attr).expanduser().absolute()
        if os.name == "nt" and not str(value).startswith("\\\\?\\"):
            value = Path("\\\\?\\" + str(value))  # Deep Windows folder trees.
        setattr(args, attr, value)
    return args


def main():
    from public_sources import PublicScheduler, PublicSync, load_config
    from git_publisher import GitPublisher
    args = arguments()
    args.dest.mkdir(parents=True, exist_ok=True)
    args.state.parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout), logging.FileHandler(args.state.parent / "studip-sync.log", encoding="utf-8")]
    previous_level, previous_propagate = LOG.level, LOG.propagate
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    for handler in handlers:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(handler)
    LOG.info("Stud.IP-Sync Version %s gestartet", VERSION)
    try:
        with single_instance(args.state.parent / "studip-sync.lock"), ExitStack() as cleanup:
            state = State(args.state)
            store = ContentStore(args.dest, state, LOG)
            publisher = GitPublisher(args, state)
            from document_extract import extract
            def after_sync():
                extract(args, state)
                return publisher.publish()
            if args.extract_only:
                report = extract(args, state)
                return 2 if report.get('failed') or report.get('partial') else 0
            if args.publish_only:
                return after_sync()
            public = PublicScheduler(args, state, store, after_sync=after_sync)
            # Always check public sources BEFORE touching Playwright/login.
            public.tick(force=True)
            private = None
            private_code = 0
            if not args.public_only:
                try:
                    from playwright.sync_api import sync_playwright
                    pw = cleanup.enter_context(sync_playwright())
                    disable_password_saving(args.profile)
                    context = pw.chromium.launch_persistent_context(str(args.profile), headless=False, accept_downloads=False)
                    def close_browser():
                        try:
                            context.close()
                        except Exception:
                            pass
                    cleanup.callback(close_browser)
                    private = Sync(context, args, state, store, public.tick)
                except Exception as exc:
                    private_code = 1
                    LOG.error("Stud.IP-Browser nicht verfügbar (%s). Öffentliche Quellen laufen weiter. Zum Aktivieren von Stud.IP das Programm nach Beheben des Browserproblems neu starten.", type(exc).__name__)
            next_private = 0
            while True:
                public.tick()
                if private and time.monotonic() >= next_private:
                    next_private = time.monotonic() + args.interval
                    try:
                        store.index_existing()
                        private_code = private.run()
                    except LoginRequired as exc:
                        private_code = 3
                        LOG.warning("Stud.IP: %s Öffentliche Quellen bleiben unabhängig aktiv.", exc)
                    except Exception as exc:
                        private_code = 2
                        LOG.error("Stud.IP-Durchlauf unvollständig (%s); öffentliche Quellen bleiben aktiv.", type(exc).__name__)
                    # Enrich the report with newly verified Stud.IP provenance.
                    try:
                        reporter = PublicSync(load_config(args.config), args, state, store)
                        try:
                            reporter.reports()
                        finally:
                            reporter.http.close()
                    except Exception as exc:
                        LOG.warning("Terminübersicht nach Stud.IP nicht erneuert (%s)", type(exc).__name__)
                    after_sync()
                    LOG.info("Stündlicher Betrieb aktiv. Literatur bleibt ausgeschlossen. Beenden mit Strg+C.")
                if args.once:
                    return public.last_code or private_code or publisher.last_code
                # This same timer also runs inside private.pause(), including
                # manual-login waiting and long authenticated download batches.
                if private:
                    try:
                        private.pause(1)
                    except Exception:
                        LOG.warning("Stud.IP-Browser geschlossen. Öffentliche Quellen laufen stündlich weiter; für Stud.IP neu starten.")
                        private = None
                else:
                    time.sleep(1)
    except KeyboardInterrupt:
        LOG.info("Synchronisation beendet.")
        return 0
    except Exception as exc:
        LOG.error("Start fehlgeschlagen (%s). Statusdatei, Ordnerrechte oder laufende Instanz prüfen.", type(exc).__name__)
        return 1
    finally:
        for handler in handlers:
            LOG.removeHandler(handler)
            handler.close()
        LOG.setLevel(previous_level)
        LOG.propagate = previous_propagate


if __name__ == "__main__":
    raise SystemExit(main())
