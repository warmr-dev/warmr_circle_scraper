"""Join one community in the droplet's own browser, in one visit.

The Ego driver (``ego_join_driver.mjs``) runs inside a Mac-only browser and
stops at the two steps it cannot do alone: the six-digit code Circle emails,
and the answers to a community's required profile questions. The code went to
a person; the answers went back to Python for a second visit. Here the browser
is ``warmr-browser.service`` on the droplet (Chrome with CDP on localhost), so
the walk runs in the process that can also read the bot's mailbox and the
answer database: the code and the answers are typed the moment the page asks.

The walk itself is the Ego driver's, ported rule for rule, because every rule
there was measured live:

- credentials are typed only on the community's own host or ``*.circle.so``
  (the 2026-09-21 auth0 incident);
- membership is Circle's own answer (``/internal_api/pundit_users``,
  ``/internal_api/spaces``), never how the page looks;
- a Cloudflare challenge stops the visit, no bypass is attempted;
- a checkout URL means paid; a form asking more than an email and a password
  goes to a person.

The result has the Ego driver's shape (``EgoJoinResult``), so the batch in
``joiner.py`` records both the same way. A walk never raises for a page-level
surprise: it answers ``driver_error`` and the batch moves on.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from circle_leads.join.cdp_driver import is_circle_host
from circle_leads.join.ego_bridge import EgoJoinResult
from circle_leads.join.forms import FormField

logger = logging.getLogger(__name__)

# --- words and selectors: kept in step with ego_join_driver.mjs -------------------
# (tests/test_cdp_join.py fails if the two lists drift apart)

JOIN_TEXTS = [
    "Join", "Join for free", "Join now", "Join community", "Sign up", "Sign up for free", "Get access",
    "Request to join", "Accept invitation", "Register for Free", "Register",
    "Join space",
    "Buy",
    "Rejoindre", "Rejoindre la communauté", "S'inscrire", "Demander à rejoindre",
    # French "Join space" (campus.lafusee.net, 2026-11-09)
    "Rejoindre l'espace",
    "Beitreten", "Jetzt beitreten", "Registrieren", "Mitglied werden",
    "Unirse", "Únete", "Unirme", "Registrarse", "Solicitar unirse",
    "Participar", "Inscrever-se", "Cadastre-se", "Entrar na comunidade",
    "Unisciti", "Iscriviti", "Dołącz", "Zarejestruj się",
    "Word lid", "Lid worden", "Registreren",
]
LOGIN_TEXTS = [
    "Log in", "Sign in", "Login",
    "Se connecter", "Connexion", "Anmelden", "Einloggen", "Iniciar sesión",
    "Iniciar sessão", "Entrar", "Accedi", "Zaloguj się", "Inloggen",
]
LOGIN_SUBMIT_TEXTS = [
    *LOGIN_TEXTS, "Continue", "Submit",
    "Continuer", "Weiter", "Continuar", "Continua", "Dalej", "Doorgaan",
]
EMAIL_STEP_TEXTS = [
    "Sign in", "Log in", "Continue", "Next",
    "Se connecter", "Continuer", "Suivant", "Anmelden", "Weiter",
    "Iniciar sesión", "Continuar", "Siguiente", "Accedi", "Continua", "Avanti",
    "Zaloguj się", "Dalej", "Inloggen", "Doorgaan",
]
LOGIN_PIVOT_TEXTS = [
    "Sign in", "Log in", "Sign in with an email", "Continue with email", "Log in with email",
    "Se connecter", "Anmelden", "Iniciar sesión", "Accedi", "Zaloguj się", "Inloggen",
]
# A login page that asks how to sign in before it shows any field: the email
# box comes only after this button (community.marketingtalentexchange.com,
# 2026-11-16 -- "Log in to your account", one "Sign in with an email" button).
EMAIL_CHOICE_TEXTS = [t for t in LOGIN_PIVOT_TEXTS if "email" in t.lower()]
PROFILE_CONTINUE_TEXTS = [
    "Continue", "Save", "Save and continue", "Next", "Done", "Finish",
    "Continuer", "Enregistrer", "Suivant", "Terminer",
    "Weiter", "Speichern", "Fertig", "Continuar", "Guardar", "Siguiente",
    "Continua", "Salva", "Avanti", "Dalej", "Zapisz", "Doorgaan", "Opslaan",
]
SIGNUP_SUBMIT_TEXTS = ["Sign up", "Create account", "Register", "Join", "Continue", "Submit"]
EMAIL_SELECTOR = (
    "input[type=email], input[name*=email i], input[autocomplete=email], input[autocomplete=username]"
)
PASSWORD_SELECTOR = "input[type=password]"
SESSION_COOKIE_NAMES = ["_circle_session", "remember_user_token", "user_session_identifier"]

# The emailed code. Circle shows it as six single-digit boxes (measured on
# /two_fa and on the join step, 2026-09-25): clicking the first box and
# inserting all six characters lets Circle's own handler fill and submit them.
CODE_INPUTS = "input[type=tel], input[inputmode=numeric], input[autocomplete=one-time-code]"
CODE_SUBMIT_TEXTS = ["Verify", "Continue", "Submit", "Confirm", "Log in", "Sign in", "Next"]
# A second code in one visit is normal (sign-in, then the join step); a third
# means the page is refusing what we type.
MAX_CODES_PER_VISIT = 2
# Circle's central login (login.circle.so) runs Cloudflare Turnstile after the
# email is typed: Continue is a disabled spinner until Cloudflare is done.
# From the Mac (2026-11-06) that took a few seconds and passed on its own; the
# walk used to look for Continue once, find nothing, and call it needs_login.
EMAIL_STEP_WAIT_MS = 30000
TURNSTILE_FRAME = "challenges.cloudflare.com"
# Circle's own hosts that are not a community: their API speaks for the
# account's personal space, never for the community being joined.
CENTRAL_LOGIN_HOSTS = ("login.circle.so", "app.circle.so")


def _circle_so_community(host: str) -> bool:
    """A community on Circle's own domain, not a custom domain.

    A password login on one of these ends the account's other central
    sessions. Session refresh therefore never types a password here.
    """
    name = (host or "").lower().strip(".")
    return name == "circle.so" or name.endswith(".circle.so")

# --- page scripts ------------------------------------------------------------------
# Module constants, not inline strings: the tests' fake page answers by
# identity, so what the walk asks the page stays visible in one place.

FETCH_JS = """async (path) => {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 15000);
  try {
    const r = await fetch(path, {credentials: 'include', headers: {Accept: 'application/json'},
                                 signal: ctl.signal});
    return {status: r.status, body: await r.text()};
  } catch (e) {
    return {status: 0, body: ''};
  } finally {
    clearTimeout(timer);
  }
}"""

SETTLE_JS = """() => {
  const text = (document.body && document.body.innerText) || '';
  return {
    ready: document.readyState,
    len: text.trim().length,
    nodes: document.getElementsByTagName('*').length,
    busy: !!document.querySelector('[aria-busy="true"], [role="progressbar"]'),
  };
}"""

PAGE_STATE_JS = """({joinTexts, loginTexts}) => {
  const norm = (t) => (t || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const joinSet = new Set(joinTexts.map(norm));
  const loginSet = new Set(loginTexts.map(norm));
  const clickable = [...document.querySelectorAll('button, a, [role=button]')]
    .map((el) => norm(el.textContent)).filter(Boolean);
  const bodyText = document.body.innerText || '';
  return {
    inviteOnlyGate: /this is a private community/i.test(bodyText) &&
      /doesn.?t look like you have access|admin may need to add you/i.test(bodyText),
    hasLogin: clickable.some((t) => loginSet.has(t)),
    hasJoin: clickable.some((t) => joinSet.has(t)),
    onCheckout: /\\/checkout(\\/|$)/.test(location.pathname),
    subscriptionExpired: /\\/subscription_expired(\\/|$)/.test(location.pathname),
    newMemberOnboarding: /\\/settings\\/profile/.test(location.pathname) && /new_state=true/.test(location.search),
    challenge: /verifying you are human|checking your browser|attention required|just a moment/i.test(bodyText),
    url: location.href,
  };
}"""

POST_CLICK_JS = """() => {
  const bodyText = document.body.innerText || '';
  const formQuestions = [...document.querySelectorAll('form label, form textarea, form input[type=text]')]
    .map((el) => (el.closest('label')?.textContent || el.getAttribute('placeholder') ||
                  el.getAttribute('aria-label') || '').trim())
    .filter(Boolean);
  return {
    pending: /pending approval|awaiting approval|request (has been )?(received|submitted)|thank you for (applying|your interest)/i.test(bodyText),
    formQuestions: [...new Set(formQuestions)],
    onCheckout: /\\/checkout/.test(location.pathname),
    newMemberOnboarding: /\\/settings\\/profile/.test(location.pathname) && /new_state=true/.test(location.search),
    url: location.href,
  };
}"""

MARK_CLICK_JS = """(wanted) => {
  const norm = (t) => (t || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  document.querySelectorAll('[data-warmr-click]').forEach((el) => el.removeAttribute('data-warmr-click'));
  const visible = (el) => !!(el.offsetParent || el.getClientRects().length) && !el.disabled;
  const candidates = [...document.querySelectorAll('button, a, [role=button], input[type=submit]')].filter(visible);
  for (const text of wanted) {
    const t = norm(text);
    const el = candidates.find((c) => norm(c.textContent || c.value) === t);
    if (el) { el.setAttribute('data-warmr-click', '1'); return text; }
  }
  return null;
}"""

FIELDS_JS = """({emailSelector, passwordSelector}) => ({
  hasEmail: !!document.querySelector(emailSelector),
  hasPassword: !!document.querySelector(passwordSelector),
})"""

SIGNUP_SHAPE_JS = """({emailSelector}) => {
  const form = [...document.querySelectorAll('form')].find((f) => f.querySelector('input[type=password]'));
  if (!form) return {fillable: false, reason: 'no form holds a password field'};
  const visible = (el) => {
    const style = window.getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden' && el.type !== 'hidden';
  };
  const kinds = [...form.querySelectorAll('input, textarea, select')]
    .filter(visible)
    .filter((el) => !['submit', 'button', 'image', 'reset'].includes(el.type))
    .map((el) => {
      if (el.tagName !== 'INPUT') return el.tagName.toLowerCase();
      if (el.type === 'password') return 'password';
      if (el.matches(emailSelector)) return 'email';
      return (el.type || 'text').toLowerCase();
    });
  const asked = [...new Set(kinds.filter((k) => !['email', 'password', 'checkbox'].includes(k)))];
  return {
    fillable: asked.length === 0 && kinds.includes('password'),
    hasEmail: kinds.includes('email'),
    reason: asked.length ? `the form also asks for ${asked.join(', ')}` : '',
  };
}"""

SPACE_LINKS_JS = """() => [...new Set([...document.querySelectorAll('a[href*="/c/"]')]
  .map((a) => { try { return new URL(a.href, location.href); } catch (e) { return null; } })
  .filter((u) => u && u.origin === location.origin)
  .map((u) => u.pathname))]"""

CODE_PAGE_JS = """(inputs) => {
  const text = (document.body && document.body.innerText) || '';
  if (/\\/two_fa/.test(location.pathname)) return true;
  return /check your inbox|verification code|enter the code we sent/i.test(text) &&
    document.querySelectorAll(inputs).length > 0;
}"""

PROFILE_FIELD_ELEMENTS_JS = """(prefix) => [...document.querySelectorAll('[name^="' + prefix + '"]')]
  .map((e) => ({
    tag: e.tagName.toLowerCase(),
    type: (e.getAttribute('type') || '').toLowerCase(),
    name: e.getAttribute('name'),
    value: e.getAttribute('value'),
    label: (e.closest('label')?.textContent || '').trim(),
    visible: !!(e.offsetParent || e.getClientRects().length),
  }))"""

# Circle draws a choice profile field with its own widgets, not native inputs
# (measured on community.marketingtalentexchange.com, 2026-11-16). Each custom
# field sits in [data-testid=profile-custom-field] with a hidden
# `...<index>.profile_field_id`. A one-option field is a button[role=combobox]
# that opens [role=option] items; a checkbox field with choices is a group of
# span[role=checkbox] (aria-checked), each named by its <label>. Typing the
# answer into the combobox's hidden input, as the walk did, chose nothing.
CHOICE_WIDGET_JS = """(prefix) => {
  document.querySelectorAll('[data-warmr-click]').forEach((el) => el.removeAttribute('data-warmr-click'));
  const id = document.querySelector('[name="' + prefix + 'profile_field_id"]');
  const scope = id && id.closest('[data-testid=profile-custom-field]');
  if (!scope) return null;
  if (scope.querySelector('[role=checkbox]')) return 'checkboxes';
  const box = scope.querySelector('[role=combobox]');
  if (!box || scope.querySelector('[name="' + prefix + 'payload"]')) return null;  // location
  box.setAttribute('data-warmr-click', '1');
  return 'combobox';
}"""

MARK_OPTION_JS = """(wanted) => {
  const norm = (t) => (t || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  document.querySelectorAll('[data-warmr-click]').forEach((el) => el.removeAttribute('data-warmr-click'));
  const visible = (el) => !!(el.offsetParent || el.getClientRects().length);
  const option = [...document.querySelectorAll('[role=option]')]
    .find((o) => visible(o) && norm(o.textContent) === norm(wanted));
  if (!option) return false;
  option.setAttribute('data-warmr-click', '1');
  return true;
}"""

COMBOBOX_TEXT_JS = """(prefix) => {
  const id = document.querySelector('[name="' + prefix + 'profile_field_id"]');
  const box = id && id.closest('[data-testid=profile-custom-field]')?.querySelector('[role=combobox]');
  return box ? box.textContent.replace(/\\s+/g, ' ').trim() : '';
}"""

# {prefix, wanted}: "checked" (already), "marked" (click it), or null (no
# such box in this field).
CHECKBOX_OPTION_JS = """({prefix, wanted}) => {
  const norm = (t) => (t || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  document.querySelectorAll('[data-warmr-click]').forEach((el) => el.removeAttribute('data-warmr-click'));
  const id = document.querySelector('[name="' + prefix + 'profile_field_id"]');
  const scope = id && id.closest('[data-testid=profile-custom-field]');
  if (!scope) return null;
  for (const box of scope.querySelectorAll('[role=checkbox]')) {
    const ids = (box.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean);
    const text = ids.map((i) => document.getElementById(i)?.textContent || '').join(' ') ||
      (box.closest('label')?.textContent || '');
    if (norm(text) !== norm(wanted)) continue;
    if (box.getAttribute('aria-checked') === 'true') return 'checked';
    box.setAttribute('data-warmr-click', '1');
    return 'marked';
  }
  return null;
}"""

# A "location" profile field (hrone, firefly; seen 2026-11-09) is a search box
# (input[role=combobox], "Search location") over Circle's place suggestions;
# the value Circle saves is the picked place's id in a hidden
# `...<index>.payload` input next to it. Typing into that hidden input instead
# would save the bare text, so the field is filled only through a suggestion.
LOCATION_INPUT_JS = """(prefix) => {
  document.querySelectorAll('[data-warmr-location]').forEach((e) => e.removeAttribute('data-warmr-location'));
  const hidden = document.querySelector('[name="' + prefix + 'payload"]');
  const box = hidden && hidden.parentElement && hidden.parentElement.querySelector('input[role=combobox]');
  if (!box) return false;
  box.setAttribute('data-warmr-location', '1');
  return true;
}"""

# The first suggestion that starts with the place the bot typed ("Vietnam" ->
# "Vietnam", not "Vietnam, Yondó, Antioquia, Colombia" further down).
PICK_LOCATION_JS = """(wanted) => {
  const norm = (t) => (t || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  document.querySelectorAll('[data-warmr-click]').forEach((el) => el.removeAttribute('data-warmr-click'));
  const option = [...document.querySelectorAll('[role=option]')]
    .find((o) => norm(o.textContent).startsWith(norm(wanted)));
  if (!option) return null;
  option.setAttribute('data-warmr-click', '1');
  return (option.textContent || '').trim();
}"""

LOCATION_VALUE_JS = """(prefix) => {
  const hidden = document.querySelector('[name="' + prefix + 'payload"]');
  return hidden ? hidden.value || '' : '';
}"""

# Circle's own "I agree to the terms and privacy policy" under Permissions on
# "Create a profile" (seen 2026-11-06): not a profile field, so the answer
# database never sees it, and Continue stays disabled until it is ticked.
# Agreeing to a community's terms is what forms.py already allows for a
# checkbox; only an unticked box whose label says so is touched. Base UI draws
# the box as a role=checkbox element next to a nameless native input.
TERMS_CONSENT_JS = """() => {
  const re = /\\bagree\\b[^.]{0,60}\\b(terms|privacy)\\b/i;
  document.querySelectorAll('[data-warmr-click]').forEach((el) => el.removeAttribute('data-warmr-click'));
  for (const input of document.querySelectorAll('input[type=checkbox]')) {
    if (input.checked) continue;
    const label = ((input.labels && input.labels[0] && input.labels[0].textContent) ||
                   (input.closest('label') && input.closest('label').textContent) || '')
      .replace(/\\s+/g, ' ').trim();
    if (!re.test(label)) continue;
    const scope = input.closest('label') || input.parentElement;
    const ctrl = (scope && scope.querySelector('[role=checkbox]')) || input;
    ctrl.setAttribute('data-warmr-click', '1');
    return label.slice(0, 120);
  }
  return null;
}"""

CHECKED_JS = """(name) => !!document.querySelector('[name="' + name + '"]').checked"""
SELECTED_JS = """(name) => [...document.querySelector('[name="' + name + '"]').selectedOptions]
  .map((o) => o.textContent.trim())"""

_TRANSIENT = re.compile(
    r"reading 'innerText'|reading 'body'|Cannot read properties of null|"
    r"Execution context was destroyed|because of a navigation",
    re.IGNORECASE,
)
_NOT_A_PAGE = ("about:blank", "chrome-error:")


class _ForeignLogin(Exception):
    """The credential form is on a host that is not Circle."""


def _has_value(cmpf: Any) -> bool:
    """Whether a member's answer to a profile field is already there."""
    if not isinstance(cmpf, dict):
        return False
    for key, value in cmpf.items():
        if key in ("id", "created_at", "updated_at", "profile_field_id", "community_member_id"):
            continue
        if value is None or value == "" or value is False:
            continue
        if isinstance(value, (list, dict)) and not value:
            continue
        return True
    return False


def _choice_text(choice: Any) -> str:
    if isinstance(choice, dict):
        for key in ("value", "label", "name", "text"):
            if choice.get(key) is not None:
                return str(choice[key])
        return ""
    return str(choice)


class _Walk:
    """One visit to one community. Every method answers what the page did."""

    def __init__(self, page, url: str, *, email: str | None, password: str | None,
                 fetch_code: Callable[[datetime], str | None] | None,
                 answer_profile: Callable[[list[FormField]], Any] | None,
                 screenshot_dir: str | None, now: Callable[[], datetime]):
        self.page = page
        self.url = url
        self.community_host = (urlparse(url).hostname or "").lower()
        self.email = email
        self.password = password
        self.fetch_code = fetch_code
        self.answer_profile = answer_profile
        self.screenshot_dir = screenshot_dir
        self.now = now
        # A code for this visit is mailed after it began; an older one belongs
        # to another visit and would only be refused.
        self.code_since = now() - timedelta(seconds=5)
        self.codes_typed = 0
        self.profile_step_done = False

    # --- results -----------------------------------------------------------------

    def _shot(self, tag: str) -> str | None:
        if not self.screenshot_dir:
            return None
        try:
            path = Path(self.screenshot_dir) / f"{tag}-{int(time.time() * 1000)}.png"
            self.page.screenshot(path=str(path))
            return str(path)
        except Exception:  # noqa: BLE001 - a screenshot must never change the outcome
            return None

    def _done(self, status: str, detail: str, *, cookies: list | None = None,
              tag: str | None = None) -> EgoJoinResult:
        return EgoJoinResult(status=status, detail=detail, screenshot=self._shot(tag or status),
                             cookies=cookies)

    # --- the page ------------------------------------------------------------------

    def _url(self) -> str:
        try:
            return str(self.page.url or "")
        except Exception:  # noqa: BLE001
            return ""

    def _eval(self, script: str, arg: Any = None) -> Any:
        """Evaluate, riding out a page that is mid-navigation."""
        for delay_ms in (800, 1600, 2400):
            try:
                return self.page.evaluate(script) if arg is None else self.page.evaluate(script, arg)
            except Exception as exc:  # noqa: BLE001 - Playwright raises its own Error
                if not _TRANSIENT.search(str(exc)):
                    raise
                self.page.wait_for_timeout(delay_ms)
        return self.page.evaluate(script) if arg is None else self.page.evaluate(script, arg)

    def _fetch_json(self, path: str) -> tuple[int, Any]:
        try:
            raw = self._eval(FETCH_JS, path) or {}
        except Exception:  # noqa: BLE001
            return 0, None
        try:
            return int(raw.get("status") or 0), json.loads(raw.get("body") or "")
        except ValueError:
            return int(raw.get("status") or 0), None

    def _settle(self, max_ms: int = 15000) -> bool:
        """Wait until a client-rendered page has rendered: network quiet, some
        text, nothing busy, and the DOM unchanged between two looks."""
        deadline = time.monotonic() + max_ms / 1000
        try:
            self.page.wait_for_load_state("networkidle", timeout=max_ms)
        except Exception:  # noqa: BLE001 - a chatty page never goes idle
            pass
        last = None
        while time.monotonic() < deadline:
            try:
                snap = self.page.evaluate(SETTLE_JS)
            except Exception:  # noqa: BLE001 - mid-navigation
                snap = None
            if (snap and last and snap.get("ready") == "complete" and snap.get("len", 0) > 40
                    and not snap.get("busy") and snap.get("len") == last.get("len")
                    and snap.get("nodes") == last.get("nodes")):
                return True
            last = snap
            self.page.wait_for_timeout(600)
        return False

    def _navigate(self, target: str) -> dict | None:
        """Open ``target``; a dict says why it could not be opened."""
        for attempt in range(2):
            try:
                self.page.goto(target, timeout=40_000)
                return None
            except Exception as exc:  # noqa: BLE001
                message = str(exc)
                code_match = re.search(r"net::[A-Z_]+", message)
                code = code_match.group(0) if code_match else message[:120]
                now = self._url()
                if "ERR_NAME_NOT_RESOLVED" in message:
                    where = (f" (redirect ended at {now})"
                             if now and not now.startswith(_NOT_A_PAGE) and now != target else "")
                    return {"status": "dead_host",
                            "detail": f"Host no longer resolves: {target}{where} -- {code}."}
                if "ERR_ABORTED" in message:
                    self.page.wait_for_timeout(3000)
                    after = self._url()
                    if after and not after.startswith(_NOT_A_PAGE):
                        return None
                    continue
                if attempt == 0 and re.search(r"timeout|timed out|ERR_TIMED_OUT|ERR_CONNECTION",
                                              message, re.IGNORECASE):
                    continue
                return {"status": "nav_failed", "detail": f"Could not open {target}: {code}."}
        return {"status": "nav_failed",
                "detail": f"Could not open {target}: the load kept aborting after a retry."}

    def _origin(self) -> str:
        parsed = urlparse(self._url() or self.url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def _page_state(self) -> dict:
        return self._eval(PAGE_STATE_JS, {"joinTexts": JOIN_TEXTS, "loginTexts": LOGIN_TEXTS})

    def _post_click_state(self) -> dict:
        return self._eval(POST_CLICK_JS)

    def _click_first(self, texts: list[str]) -> str | None:
        hit = self._eval(MARK_CLICK_JS, texts)
        if not hit:
            return None
        try:
            self.page.click('[data-warmr-click="1"]')
            return hit
        except Exception:  # noqa: BLE001
            return None

    def _turnstile_shown(self) -> bool:
        """A Cloudflare Turnstile widget is on the page (its iframe)."""
        try:
            return any(TURNSTILE_FRAME in (f.url or "") for f in self.page.frames)
        except Exception:  # noqa: BLE001 - no frames to ask, or mid-navigation
            return False

    def _click_email_step(self) -> str | None:
        """Click Continue/Sign in after the email, once Circle enables it.

        The wait is for Cloudflare's own check to finish by itself; nothing on
        the widget is touched. A widget that wants a person is the caller's to
        report as a challenge.
        """
        deadline = time.monotonic() + EMAIL_STEP_WAIT_MS / 1000
        while True:
            if self._on_code_page():
                return "(code page)"
            hit = self._click_first(EMAIL_STEP_TEXTS)
            if hit or time.monotonic() >= deadline:
                return hit
            self.page.wait_for_timeout(1000)

    def _await_after_email_step(self, fields: Callable[[], dict], max_ms: int = 20000) -> None:
        """After Continue, wait for what it opens: the code boxes, a password
        field, or at least a page without the email form. Circle shows the
        email form with a spinner for a few seconds while it sends the code;
        reading the page then filled the email again and waited for a Continue
        that never came back (2026-11-06)."""
        deadline = time.monotonic() + max_ms / 1000
        while time.monotonic() < deadline:
            if self._on_code_page():
                return
            f = fields()
            if f.get("hasPassword") or not f.get("hasEmail"):
                return
            self.page.wait_for_timeout(1000)

    def _member_state(self) -> dict:
        """Who Circle says we are here. api=False: not a Circle page at all.

        Circle's central login answers too, but about the account's own
        personal space ("Erksh's Circle", always a member): on 2026-11-06 that
        recorded autohive as joined from its sign-in page. So it never counts.
        """
        if (urlparse(self._url()).hostname or "").lower() in CENTRAL_LOGIN_HOSTS:
            return {"api": False, "status": 0}
        status, data = self._fetch_json("/internal_api/pundit_users")
        if status != 200 or not isinstance(data, dict) or "current_community" not in data:
            return {"api": False, "status": status}
        user = data.get("current_user") or None
        member = data.get("current_community_member") or None
        email = str((user or {}).get("email") or "").lower()
        expected = (self.email or "").lower()
        return {
            "api": True,
            "logged_in": bool(user),
            "other_account": bool(user) and bool(expected) and bool(email) and email != expected,
            "is_member": bool(member),
        }

    def _api_readable(self) -> dict:
        """Can this session read the community? 400 "Please confirm before
        proceeding" means the new-member profile step is still open."""
        status, data = self._fetch_json("/internal_api/spaces")
        message = str(data.get("message") or "") if isinstance(data, dict) else ""
        return {
            "ok": status == 200 and not (isinstance(data, dict) and data.get("success") is False),
            "status": status,
            "profile_pending": status == 400 and "please confirm" in message.lower(),
            "message": message,
        }

    def _session_cookies(self) -> list[dict]:
        """The member session for the page's own host, shaped for
        replay_store.connect_host. The domain is the host the page ended on."""
        here = self._url()
        host = (urlparse(here).hostname or self.community_host).lower()
        if host in CENTRAL_LOGIN_HOSTS:
            # The account's own Circle login, not a community session: stored,
            # it became a "community" the watcher polled (2026-11-06).
            return []
        try:
            jar = self.page.context.cookies(here)
        except Exception:  # noqa: BLE001
            return []
        return [{"name": c["name"], "value": c["value"], "domain": host}
                for c in jar if c.get("name") in SESSION_COOKIE_NAMES]

    # --- credentials ------------------------------------------------------------------

    def _fill_credential(self, selector: str, value: str) -> None:
        """The only place credentials are typed. Refuses unless the page is Circle.

        Circle sends ``<slug>.circle.so`` on to the community's custom domain,
        so the form can sit on a host that is not the one we opened. That host
        counts only when Circle's own API answers on it
        (``/internal_api/pundit_users`` with ``current_community``) -- the
        auth0 page that took the password on 2026-09-21 answers nothing of
        the sort, and neither does a community's marketing site.
        """
        here = self._url()
        host = (urlparse(here).hostname or "").lower()
        if getattr(self, "_credential_hosts", "circle") == "community":
            # Session refresh of a custom domain types the password only on
            # that host. login.circle.so and any other host are refused: a
            # full central re-login ends the bot's other *.circle.so sessions.
            if host not in {self.community_host, f"www.{self.community_host}"}:
                raise _ForeignLogin(host or "an unknown page")
        if not is_circle_host(here, self.community_host):
            if not host or not self._member_state()["api"]:
                raise _ForeignLogin(host or "an unknown page")
            logger.info("following Circle's redirect to its own domain %s", host)
            self.community_host = host
        # Circle's fields are React-controlled; fill() goes through input
        # events, which React listens to.
        self.page.fill(selector, value)

    def _attempt_login(self, *, on_login_page: bool) -> dict:
        """Click Log in, then fill whatever email/password form appears -- or
        notice that Circle signed us in silently. Never guesses past an
        unrecognized shape."""
        if not on_login_page and not self._click_first(LOGIN_TEXTS):
            return {"ok": False, "reason": "could not click a Log in/Sign in control"}

        def fields() -> dict:
            try:
                return self._eval(FIELDS_JS, {"emailSelector": EMAIL_SELECTOR,
                                              "passwordSelector": PASSWORD_SELECTOR})
            except Exception:  # noqa: BLE001
                return {"hasEmail": False, "hasPassword": False}

        saw_form = False
        chose_email = False
        for _ in range(8):
            self.page.wait_for_timeout(800)
            ms = self._member_state()
            if ms["api"] and ms.get("logged_in"):
                return {"ok": True}  # resolved silently, no form shown
            f = fields()
            if f.get("hasEmail") or f.get("hasPassword"):
                saw_form = True
                break
            # The page asks how to sign in first; only "Sign in with an email"
            # brings the box. The walk used to wait out the 6.4s for a field
            # that never came and hand the community to a person.
            if not chose_email and self._click_first(EMAIL_CHOICE_TEXTS):
                chose_email = True
        if not saw_form:
            return {"ok": False,
                    "reason": "clicking Log in neither signed in nor showed a form within 6.4s"}

        for _ in range(4):
            # Circle's central login now mails a code straight after the email
            # (2026-11-06, "Enter your verification code", password only behind
            # a link). The email box stays on that page, so look for the code
            # boxes first; the caller types the code (_code_step).
            if self._on_code_page():
                return {"ok": True}
            f = fields()
            try:
                if f.get("hasPassword"):
                    if f.get("hasEmail"):
                        self._fill_credential(EMAIL_SELECTOR, self.email or "")
                    self._fill_credential(PASSWORD_SELECTOR, self.password or "")
                    if not self._click_first(LOGIN_SUBMIT_TEXTS):
                        return {"ok": False, "reason": "filled credentials but found no submit control"}
                    self.page.wait_for_timeout(2000)
                    self._settle(12000)
                    return {"ok": True}
                if f.get("hasEmail"):
                    self._fill_credential(EMAIL_SELECTOR, self.email or "")
                    # "Sign in" before "Continue": an email-first form that
                    # defaults to *creating* an account shows "Sign up" with a
                    # "Sign in" link beside it. Never click "Sign up" here.
                    if not self._click_email_step():
                        if self._turnstile_shown():
                            return {"ok": False, "challenge": True}
                        return {"ok": False, "reason": "filled email but found no Sign in/Continue "
                                                       "control before a password step "
                                                       f"within {EMAIL_STEP_WAIT_MS // 1000}s"}
                    self.page.wait_for_timeout(1500)
                    self._await_after_email_step(fields)
                    continue
            except _ForeignLogin as exc:
                return {"ok": False, "foreign": str(exc)}
            if not self._click_first(LOGIN_PIVOT_TEXTS):
                return {"ok": False, "reason": "no recognizable email/password field, and no known "
                                               "pivot control, after clicking Log in"}
            self.page.wait_for_timeout(1500)
        return {"ok": False, "reason": "no email/password form reached after 4 navigation hops"}

    # --- the emailed code ---------------------------------------------------------------

    def _on_code_page(self) -> bool:
        try:
            return bool(self._eval(CODE_PAGE_JS, CODE_INPUTS))
        except Exception:  # noqa: BLE001
            return False

    def _code_step(self, where: str, *, member: bool) -> EgoJoinResult | None:
        """Type the code Circle just mailed. None when the page moved past it.

        ``member``: the code is asked after the join itself -- the membership
        is there and only this account can finish it (``email_code_needed``,
        recorded as profile_pending). Before that it is a login that did not
        complete (``login_code_needed``, a handoff).
        """
        status = "email_code_needed" if member else "login_code_needed"
        if self.fetch_code is None:
            return self._done(status,
                              f"Circle asks for the emailed code {where}, and this run has no "
                              "mailbox to read it from.")
        if self.codes_typed >= MAX_CODES_PER_VISIT:
            return self._done(status,
                              f"Circle asks for an emailed code {where} again after "
                              f"{self.codes_typed} were typed in this visit -- stopped.")
        try:
            code = self.fetch_code(self.code_since)
        except Exception as exc:  # noqa: BLE001 - EmailCodeError and IMAP trouble alike
            return self._done(status,
                              f"Circle asks for the emailed code {where}; the mailbox could not be "
                              f"read ({type(exc).__name__}: {str(exc)[:200]}).")
        if not code:
            return self._done(status,
                              f"Circle asks for the emailed code {where}; none arrived in the "
                              "bot's mailbox within the wait.")
        boxes = self.page.query_selector_all(CODE_INPUTS)
        if not boxes:
            return self._done(status,
                              f"Got the emailed code {where}, but the page shows no field for it "
                              f"({self._url()}).")
        boxes[0].click()
        self.page.keyboard.insert_text(code)
        self.codes_typed += 1
        self.code_since = self.now()  # a later code must be newer than this one
        self.page.wait_for_timeout(2500)
        if self._on_code_page():
            self._click_first(CODE_SUBMIT_TEXTS)
            self.page.wait_for_timeout(2500)
        self._settle(12000)
        if self._on_code_page():
            return self._done(status,
                              f"Typed the emailed code {where}; Circle still asks for it "
                              "(expired, or a newer one was sent).", tag="code-refused")
        return None

    # --- sign in -------------------------------------------------------------------------

    def _central_entry(self) -> bool:
        """Enter through the account's Circle-wide session, if the browser has one.

        A full sign-in (email, code) on a community behind Circle's central
        login ends this account's sessions in the other such communities: on
        2026-11-09 six re-entries in a row left only the last of the six
        sessions alive. Opening login.circle.so/sign_in?request_host=<host>
        while the browser still holds the central session lands back on the
        community signed in and ends none -- six of those in a row left all
        11 bot sessions answering. So that is tried first. When it does not
        sign us in, the page goes back to the community, unchanged.
        """
        here = urlparse(self._url())
        host = (here.hostname or "").lower()
        if not host or host in CENTRAL_LOGIN_HOSTS:
            return False
        origin = f"{here.scheme}://{here.netloc}"
        if self._navigate(f"https://{CENTRAL_LOGIN_HOSTS[0]}/sign_in?request_host={host}"):
            return False
        self._settle()
        if (urlparse(self._url()).hostname or "").lower() == host:
            ms = self._member_state()
            if ms["api"] and ms.get("logged_in") and not ms.get("other_account"):
                logger.info("signed in to %s through the central session", host)
                return True
        if self._navigate(origin):
            return False
        self._settle()
        return False

    def _sign_in(self, *, has_login_control: bool = True) -> EgoJoinResult | None:
        """Sign in as this account. None when signed in; a result when stopped."""
        if not (self.email and self.password):
            return self._done("needs_login", "Not signed in and no credentials configured.")
        if self._central_entry():
            return None
        on_login_page = False
        if not has_login_control:
            nav = self._navigate(f"{self._origin()}/users/sign_in")
            if nav:
                return self._done("needs_login", f"Signed out, no Log in control, and "
                                                 f"{self._origin()}/users/sign_in did not open: "
                                                 f"{nav['detail']}")
            self._settle()
            on_login_page = True
        login = self._attempt_login(on_login_page=on_login_page)
        if login.get("foreign"):
            return self._done(
                "external_login",
                f"The community signs in through its own site ({login['foreign']}), not Circle "
                "-- it needs an account there. The bot never types the Circle login outside Circle.",
            )
        if login.get("challenge"):
            return self._done(
                "challenge_stop",
                "Cloudflare asks to verify a human on the login form (Turnstile checkbox) and "
                f"Continue stayed disabled for {EMAIL_STEP_WAIT_MS // 1000}s -- a person has to "
                "check it; no bypass attempted.",
                tag="login-challenge",
            )
        if not login.get("ok"):
            return self._done("needs_login", f"Automatic login failed ({login.get('reason')}).",
                              tag="login-failed")
        self._settle()
        if self._on_code_page():
            stopped = self._code_step("at sign-in", member=False)
            if stopped:
                return stopped
        state = self._page_state()
        if state.get("challenge"):
            return self._done("challenge_stop", "A challenge appeared right after login -- stopped, "
                                                "no bypass attempted.", tag="challenge-after-login")
        ms = self._member_state()
        if ms.get("other_account"):
            return self._done("wrong_account",
                              "After login a different Circle account is signed in -- not joining as it.")
        if (not ms.get("logged_in")) if ms["api"] else state.get("hasLogin"):
            return self._done("needs_login", "Submitted login but still signed out (wrong password "
                                             "on this host?).", tag="still-logged-out")
        return None

    # --- refresh an expired member session ------------------------------------------------

    def refresh(self) -> EgoJoinResult:
        """Sign this already-joined community back in and capture its cookies.

        ``*.circle.so`` uses only the central entry. A full email-and-code
        login on one of those communities ends the account's sessions in the
        others, so a dead central session stops (``needs_central_login``, or
        ``challenge_stop`` when Turnstile is on the page). Nothing is retried.

        A custom domain tries the central entry first, then exactly one visit
        to that community's ``/users/sign_in`` (email, password, emailed
        code). A non-Circle identity provider is ``external_login``. A
        Turnstile checkbox is ``challenge_stop``. Neither is tried again.
        """
        opened = self._navigate(self.url)
        if opened:
            return self._done(opened["status"], opened["detail"])
        self._settle()
        if self._central_entry():
            return self._refresh_captured()
        if _circle_so_community(self.community_host):
            return self._central_session_dead()
        return self._refresh_local_once()

    def _central_session_dead(self) -> EgoJoinResult:
        """The browser's Circle-wide session did not sign this host in.

        One look at the page. A challenge is recorded and not retried; the
        password is not typed.
        """
        if self._challenge_visible():
            return self._done(
                "challenge_stop",
                "Central Circle login asks for a human check (Turnstile). "
                "Stopped; nothing was retried and no password was typed. "
                "Sign the bot in on the Mac and carry the central session over.",
                tag="refresh-central-challenge",
            )
        return self._done(
            "needs_central_login",
            "The browser's central Circle session did not sign this *.circle.so "
            "community in. A full email-and-code login here would end the bot's "
            "other central sessions, so it was not attempted. Sign the bot in "
            "on the Mac and carry the central session over.",
            tag="refresh-needs-central",
        )

    def _challenge_visible(self) -> bool:
        if self._turnstile_shown():
            return True
        try:
            return bool(self._page_state().get("challenge"))
        except Exception:  # noqa: BLE001 - a mid-navigation page is not a second try
            return False

    def _refresh_local_once(self) -> EgoJoinResult:
        """One community-local sign-in. Not called for ``*.circle.so``."""
        target = f"https://{self.community_host}/users/sign_in"
        opened = self._navigate(target)
        if opened:
            return self._done(
                "needs_login",
                f"Could not open {target}: {opened['detail']}",
            )
        self._settle()
        if self._challenge_visible():
            return self._done(
                "challenge_stop",
                "Cloudflare asks to verify a human on the community login page "
                "(Turnstile). Stopped; nothing was retried.",
                tag="refresh-challenge",
            )
        here = (urlparse(self._url()).hostname or "").lower()
        if here and here not in {self.community_host, f"www.{self.community_host}"}:
            return self._off_community_host(here)
        previous = getattr(self, "_credential_hosts", "circle")
        self._credential_hosts = "community"
        try:
            login = self._attempt_login(on_login_page=True)
        finally:
            self._credential_hosts = previous
        if login.get("foreign"):
            return self._off_community_host(str(login["foreign"]))
        if login.get("challenge"):
            return self._done(
                "challenge_stop",
                "Cloudflare asks to verify a human on the community login form "
                "(Turnstile checkbox) and Continue stayed disabled. Stopped; "
                "nothing was retried.",
                tag="refresh-challenge",
            )
        if not login.get("ok"):
            return self._done(
                "needs_login",
                f"Automatic login failed ({login.get('reason')}).",
                tag="refresh-login-failed",
            )
        self._settle()
        landed = (urlparse(self._url()).hostname or "").lower()
        if landed and landed not in {self.community_host, f"www.{self.community_host}"}:
            return self._off_community_host(landed)
        if self._on_code_page():
            stopped = self._code_step("at sign-in", member=False)
            if stopped:
                return stopped
        if self._challenge_visible():
            return self._done(
                "challenge_stop",
                "A challenge appeared right after login. Stopped; nothing was retried.",
                tag="refresh-challenge-after-login",
            )
        state = self._page_state()
        member = self._member_state()
        if member.get("other_account"):
            return self._done(
                "wrong_account",
                "After login a different Circle account is signed in.",
            )
        if (not member.get("logged_in")) if member["api"] else state.get("hasLogin"):
            return self._done(
                "needs_login",
                "Submitted login but still signed out.",
                tag="refresh-still-logged-out",
            )
        return self._refresh_captured()

    def _off_community_host(self, host: str) -> EgoJoinResult:
        """The sign-in left the community. Do not type anything there."""
        name = (host or "an unknown page").lower()
        if name == "circle.so" or name.endswith(".circle.so"):
            return self._done(
                "needs_central_login",
                f"Sign-in left {self.community_host} for {name}. A full login on "
                "Circle's central host would end the bot's other central sessions, "
                "so it was not attempted.",
                tag="refresh-left-for-central",
            )
        return self._done(
            "external_login",
            f"The community signs in through its own site ({name}), not Circle. "
            "The bot never types the Circle login outside Circle.",
            tag="refresh-external-login",
        )

    def _refresh_captured(self) -> EgoJoinResult:
        """Cookies for the connection host only. Central-login cookies are empty."""
        here = (urlparse(self._url()).hostname or "").lower()
        if here not in {self.community_host, f"www.{self.community_host}"}:
            back = self._navigate(f"https://{self.community_host}/")
            if back:
                return self._done(
                    "needs_login",
                    f"Signed in, but could not return to {self.community_host} "
                    f"to read its cookies: {back['detail']}",
                )
            self._settle()
        cookies = self._session_cookies()
        if not cookies:
            return self._done(
                "incomplete_cookies",
                f"No member session cookies on {self.community_host}. Nothing was stored.",
            )
        stored = [
            {"name": c["name"], "value": c["value"], "domain": self.community_host}
            for c in cookies
        ]
        return self._done(
            "refreshed",
            f"Signed in on {self.community_host}.",
            cookies=stored,
        )

    # --- the profile step -----------------------------------------------------------------

    def _read_profile_form(self) -> dict | None:
        """Circle's own description of "Create a profile": name, time zone and
        profile_fields[] -- their index is the index in the form's input names."""
        status, data = self._fetch_json("/internal_api/signup/profile")
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("profile_fields"), list):
            return None
        missing: list[tuple[int, FormField]] = []
        for index, raw in enumerate(data["profile_fields"]):
            if not isinstance(raw, dict) or not raw.get("required"):
                continue
            if _has_value(raw.get("community_member_profile_field")):
                continue
            missing.append((index, FormField(
                id=str(raw.get("id")),
                label=str(raw.get("label") or raw.get("key") or f"field {index}"),
                field_type=str(raw.get("field_type") or "text").strip().lower(),
                required=True,
                choices=[t for t in (_choice_text(c) for c in (raw.get("choices") or [])) if t.strip()],
                description=raw.get("description") or None,
                platform_field=bool(raw.get("platform_field")),
            )))
        return {
            "has_name": bool(str(data.get("name") or "").strip()),
            "has_time_zone": bool(str(data.get("time_zone") or "").strip()),
            "missing": missing,
        }

    def _fill_profile_field(self, index: int, value: Any) -> bool:
        """Put one answer into field ``index``. Plain inputs, textareas, native
        selects, checkboxes and radios only -- a custom widget goes to a person."""
        prefix = f"community_member_profile_fields_attributes.{index}."
        if isinstance(value, str) and self._eval(LOCATION_INPUT_JS, prefix):
            return self._fill_location(prefix, value)
        if not isinstance(value, bool):
            picked = self._fill_choice_widget(prefix, value)
            if picked is not None:
                return picked
        elements = [e for e in (self._eval(PROFILE_FIELD_ELEMENTS_JS, prefix) or []) if e.get("visible")]

        def css(name: str) -> str:
            return f'[name="{name}"]'

        if isinstance(value, bool):
            box = next((e for e in elements if e.get("type") == "checkbox"), None)
            if box is None:
                return False
            if bool(self._eval(CHECKED_JS, box["name"])) != value:
                self.page.click(css(box["name"]))
            return True
        select = next((e for e in elements if e.get("tag") == "select"), None)
        if select is not None:
            wanted = [str(v) for v in (value if isinstance(value, list) else [value])]
            self.page.select_option(css(select["name"]), wanted if isinstance(value, list) else wanted[0])
            shown = self._eval(SELECTED_JS, select["name"]) or []
            return all(w in shown for w in wanted)
        radios = [e for e in elements if e.get("type") == "radio"]
        if radios:
            target = next((r for r in radios if r.get("label") == str(value)
                           or r.get("value") == str(value)), None)
            if target is None:
                return False
            self.page.click(f'[name="{target["name"]}"][value="{target["value"]}"]')
            return True
        box = next((e for e in elements if e.get("tag") == "textarea" or (
            e.get("tag") == "input" and e.get("type") in ("", "text", "url", "number", "email", "tel"))),
            None)
        if box is not None and not isinstance(value, list):
            self.page.fill(css(box["name"]), str(value))
            return True
        return False

    def _fill_choice_widget(self, prefix: str, value: Any) -> bool | None:
        """Pick options in Circle's own choice widgets (CHOICE_WIDGET_JS).
        None when the field has no such widget; False when the options did
        not take -- never typed into the widget's hidden input instead."""
        wanted = [str(v) for v in (value if isinstance(value, list) else [value])]
        kind = self._eval(CHOICE_WIDGET_JS, prefix)
        if kind == "combobox" and len(wanted) == 1:
            self.page.click('[data-warmr-click="1"]')
            for _ in range(8):     # the options render a moment after the click
                self.page.wait_for_timeout(300)
                if self._eval(MARK_OPTION_JS, wanted[0]):
                    self.page.click('[data-warmr-click="1"]')
                    self.page.wait_for_timeout(300)
                    shown = " ".join(str(self._eval(COMBOBOX_TEXT_JS, prefix) or "").split())
                    return shown.lower() == " ".join(wanted[0].split()).lower()
            try:
                self.page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001 - the list may have closed itself
                pass
            return False
        if kind == "checkboxes":
            for text in wanted:
                state = self._eval(CHECKBOX_OPTION_JS, {"prefix": prefix, "wanted": text})
                if state is None:
                    return False
                if state == "marked":
                    self.page.click('[data-warmr-click="1"]')
                    self.page.wait_for_timeout(200)
            return all(self._eval(CHECKBOX_OPTION_JS, {"prefix": prefix, "wanted": t}) == "checked"
                       for t in wanted)
        return None if kind is None else False

    def _fill_location(self, prefix: str, place: str) -> bool:
        """Type the place into Circle's location search and pick the matching
        suggestion; True once the field holds a picked place."""
        box = '[data-warmr-location="1"]'
        self.page.click(box)
        self.page.fill(box, place)
        for _ in range(10):  # suggestions come from Circle's place search
            self.page.wait_for_timeout(500)
            if self._eval(PICK_LOCATION_JS, place):
                self.page.click('[data-warmr-click="1"]')
                self.page.wait_for_timeout(500)
                return bool(self._eval(LOCATION_VALUE_JS, prefix))
        return False

    def _agree_to_terms(self) -> None:
        """Tick Circle's terms-and-privacy box on the profile step, if unticked."""
        try:
            label = self._eval(TERMS_CONSENT_JS)
            if label:
                self.page.click('[data-warmr-click="1"]')
                self.page.wait_for_timeout(500)
                logger.info("profile step: ticked %r", label)
        except Exception:  # noqa: BLE001 - a missing box leaves Continue to decide
            logger.info("profile step: terms box could not be ticked", exc_info=True)

    def _complete_profile_step(self) -> EgoJoinResult | None:
        """One pass over "Create a profile". None to look again; a result when stopped."""
        if self._on_code_page():
            return self._code_step("on the profile step", member=True)
        if "/settings/profile" not in self._url():
            nav = self._navigate(f"{self._origin()}/settings/profile?new_state=true")
            if nav:
                return self._done("profile_incomplete",
                                  f"Member, but the profile page did not open: {nav['detail']}")
            self._settle()
        form = self._read_profile_form()
        if form is None:
            return self._done("profile_incomplete", "Member, but Circle did not describe the profile "
                                                    "form (/internal_api/signup/profile).")
        if not form["has_name"] or not form["has_time_zone"]:
            empty = "Full name" if not form["has_name"] else "Timezone"
            return self._done("profile_incomplete",
                              f"Profile step: {empty} is empty and is not something the bot fills.")
        if form["missing"]:
            fields = [f for _, f in form["missing"]]
            resolution = self.answer_profile(fields) if self.answer_profile else None
            answers = dict(getattr(resolution, "answers", None) or {})
            unanswered = [f for f in fields if answers.get(f.id) is None]
            if resolution is None or unanswered:
                labels = unanswered or fields
                return self._done("profile_incomplete",
                                  "Required profile question(s) the bot may not answer: "
                                  + ", ".join(f'"{f.label}"' for f in labels)
                                  + " -- answer them in join_form_answers, then run again.")
            for index, f in form["missing"]:
                try:
                    filled = self._fill_profile_field(index, answers[f.id])
                except Exception:  # noqa: BLE001
                    filled = False
                if not filled:
                    return self._done("profile_incomplete",
                                      f'Profile step: could not fill required "{f.label}" '
                                      f"({f.field_type}) -- custom widget?")
        self._agree_to_terms()
        if not self._click_first(PROFILE_CONTINUE_TEXTS):
            if self._on_code_page():
                return self._code_step("on the profile step", member=True)
            return self._done("profile_incomplete", "Profile step: no Continue/Save button found.")
        self.profile_step_done = True
        self.page.wait_for_timeout(1500)
        self._settle()
        return None

    def _finish_membership(self, how: str) -> EgoJoinResult:
        """We are a member: make the membership usable, then report it."""
        for attempt in range(4):
            readable = self._api_readable()
            if readable["ok"]:
                saved = " (the bot saved the new-member profile step)." if self.profile_step_done else "."
                return self._done("joined", f"{how} -- member, and the community API answers{saved}",
                                  cookies=self._session_cookies())
            if self._on_code_page():
                stopped = self._code_step("before the membership is usable", member=True)
                if stopped:
                    return stopped
                continue
            if not readable["profile_pending"]:
                # Onboarding pages (welcome, pick spaces) can sit between the
                # profile and the community; a Continue-type button moves on.
                if attempt < 3 and self._click_first(PROFILE_CONTINUE_TEXTS):
                    self.page.wait_for_timeout(1500)
                    self._settle()
                    continue
                message = f' "{readable["message"]}"' if readable["message"] else ""
                return self._done("unclear",
                                  f"Member, but the community API answers {readable['status']}{message}.")
            stopped = self._complete_profile_step()
            if stopped:
                return stopped
        return self._done("profile_incomplete", "Profile step still open after 4 passes.")

    # --- the join ------------------------------------------------------------------------

    def _stopped_by_gate(self, state: dict) -> EgoJoinResult | None:
        if state.get("inviteOnlyGate"):
            return self._done("invite_skip", "Private community, no self-serve join -- \"the admin may "
                                             f"need to add you as a member\" ({state.get('url')}).",
                              tag="invite-only-gate")
        if state.get("subscriptionExpired"):
            return self._done("subscription_expired_skip",
                              f"Community's own Circle subscription has lapsed ({state.get('url')}) "
                              "-- nothing to join.", tag="subscription-expired")
        if state.get("challenge"):
            return self._done("challenge_stop", "Cloudflare/human-verification challenge detected -- "
                                                "stopped, no bypass attempted.", tag="challenge")
        if state.get("onCheckout"):
            return self._done("paid_skip", f"Landed on a checkout/paywall URL ({state.get('url')}) "
                                           "-- no free tier reachable.", tag="checkout-no-free-tier")
        return None

    def _open_space_with_join(self) -> bool:
        """Some communities show a signed-in visitor a Join control only inside
        a space. Try up to three that are not events spaces."""
        paths = self._eval(SPACE_LINKS_JS) or []
        origin = self._origin()
        for target in [p for p in paths if "event" not in p.lower()][:3]:
            if self._navigate(origin + target):
                continue
            self._settle()
            if self._page_state().get("hasJoin"):
                return True
        return False

    def _try_signup_form(self, clicked: str) -> EgoJoinResult | dict:
        """Fill a sign-up form that asks for nothing but an email and a
        password. A result when it settled the visit; a dict with the reason
        when the form is anything else."""
        if not (self.email and self.password):
            return {"reason": "no credentials configured"}
        shape = self._eval(SIGNUP_SHAPE_JS, {"emailSelector": EMAIL_SELECTOR}) or {}
        if not shape.get("fillable"):
            return {"reason": shape.get("reason") or "unrecognized form"}
        try:
            if shape.get("hasEmail"):
                self._fill_credential(EMAIL_SELECTOR, self.email)
            self._fill_credential(PASSWORD_SELECTOR, self.password)
        except _ForeignLogin as exc:
            return {"reason": f"the form is on {exc}, not the community's host or circle.so -- "
                              "credentials withheld"}
        if not self._click_first(SIGNUP_SUBMIT_TEXTS):
            return {"reason": "filled the sign-up form but found no submit control"}
        self.page.wait_for_timeout(2500)
        self._settle(12000)
        if self._on_code_page():
            stopped = self._code_step("after the sign-up form", member=True)
            if stopped:
                return stopped
        after = self._post_click_state()
        if after.get("onCheckout"):
            return self._done("paid_skip", f'Clicked "{clicked}", filled the email+password sign-up '
                                           f"form, landed on checkout ({after.get('url')}).")
        ms = self._member_state()
        if ms.get("other_account"):
            return self._done("wrong_account",
                              "After the sign-up form a different Circle account is signed in -- stopped.")
        if ms.get("is_member") or after.get("newMemberOnboarding"):
            return self._finish_membership(f'Clicked "{clicked}" and filled the email+password sign-up form')
        if after.get("pending"):
            return self._done("pending_approval", f'Clicked "{clicked}", filled the sign-up form -- '
                                                  "community shows a pending-approval message.")
        return {"reason": f"submitted the sign-up form but the page ({after.get('url')}) didn't "
                          "match a known pattern"}

    def run(self) -> EgoJoinResult:
        nav = self._navigate(self.url)
        if nav:
            return self._done(nav["status"], nav["detail"])
        self._settle()

        tried_login = False
        tried_space = False
        # Extra rounds: a signed-out visitor sees only Join, which opens a
        # login dialog -- sign in, come back, click Join again; and a signed-in
        # non-member whose page has no Join control -- step into a space.
        for round_no in range(3):
            if self._on_code_page():
                stopped = self._code_step("on the community page", member=False)
                if stopped:
                    return stopped
            state = self._page_state()
            gate = self._stopped_by_gate(state)
            if gate:
                return gate
            ms = self._member_state()
            if ms.get("other_account"):
                return self._done("wrong_account", f"Another Circle account is signed in on "
                                                   f"{state.get('url')} -- not joining as it.")
            if ms.get("is_member"):
                return self._finish_membership("Signed in; already a member" if round_no
                                               else "Already a member")
            signed_out = (not ms.get("logged_in")) if ms["api"] else state.get("hasLogin")
            if signed_out and (state.get("hasLogin") or ms["api"]) and not tried_login:
                tried_login = True
                stopped = self._sign_in(has_login_control=bool(state.get("hasLogin")))
                if stopped:
                    return stopped
                continue
            if not state.get("hasJoin") and ms["api"] and ms.get("logged_in") and not tried_space:
                tried_space = True
                if self._open_space_with_join():
                    continue
            if not state.get("hasJoin"):
                who = (", not a Circle community page" if not ms["api"]
                       else ", signed in, not a member" if ms.get("logged_in") else ", signed out")
                return self._done("unclear", f"No Join control found ({state.get('url')}{who}) "
                                             "-- needs a human look.")
            clicked = self._click_first(JOIN_TEXTS)
            if not clicked:
                return self._done("unclear", "A Join-like control was detected but could not be clicked.",
                                  tag="join-control-not-clickable")
            self.page.wait_for_timeout(1500)
            self._settle()
            # Circle mails a code on the join step too (erkshtest, 2026-09-25).
            if self._on_code_page():
                stopped = self._code_step("after the Join click", member=True)
                if stopped:
                    return stopped
            after = self._post_click_state()
            if after.get("onCheckout"):
                return self._done("paid_skip", f'Clicked "{clicked}" but landed on checkout '
                                               f"({after.get('url')}) -- no free tier reachable.",
                                  tag="after-join")
            ms2 = self._member_state()
            if ms2.get("other_account"):
                return self._done("wrong_account",
                                  "After the Join click a different Circle account is signed in -- stopped.")
            if ms2.get("is_member") or after.get("newMemberOnboarding"):
                return self._finish_membership(f'Clicked "{clicked}"')
            if after.get("pending"):
                return self._done("pending_approval",
                                  f'Clicked "{clicked}" -- community shows a pending-approval message.',
                                  tag="after-join")
            if ms2["api"] and not ms2.get("logged_in") and not tried_login:
                tried_login = True
                stopped = self._sign_in()
                if stopped:
                    return stopped
                back = self._navigate(self.url)
                if back:
                    return self._done("nav_failed" if back["status"] == "dead_host" else back["status"],
                                      back["detail"])
                self._settle()
                continue
            if after.get("formQuestions"):
                signup = self._try_signup_form(clicked)
                if isinstance(signup, EgoJoinResult):
                    return signup
                return self._done("application_form_detected",
                                  f'Clicked "{clicked}"; a form appeared and was not filled '
                                  f"({signup['reason']}). Questions: "
                                  + json.dumps(after["formQuestions"][:10], ensure_ascii=False))
            return self._done("unclear", f'Clicked "{clicked}" but Circle does not report a membership '
                                         f"({after.get('url')}) -- needs a human look.", tag="after-join")
        return self._done("unclear", "Signed in, but the Join step did not produce a membership "
                                     "-- needs a human look.")


def join_community(page, url: str, *, email: str | None, password: str | None,
                   fetch_code: Callable[[datetime], str | None] | None = None,
                   answer_profile: Callable[[list[FormField]], Any] | None = None,
                   screenshot_dir: str | None = None,
                   now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> EgoJoinResult:
    """Walk one community to a membership, or to the first thing that stops it.

    ``fetch_code(since)`` returns the code Circle mailed after ``since`` (or
    None); ``answer_profile(fields)`` returns a ``forms.FormResolution``. A
    page-level surprise comes back as ``driver_error``, never as an exception:
    it is about this community, not about the batch.
    """
    walk = _Walk(page, url, email=email, password=password, fetch_code=fetch_code,
                 answer_profile=answer_profile, screenshot_dir=screenshot_dir, now=now)
    try:
        return walk.run()
    except Exception as exc:  # noqa: BLE001 - see the docstring
        logger.warning("join walk on %s failed: %s", url, exc, exc_info=True)
        return EgoJoinResult(status="driver_error",
                             detail=f"Driver error: {str(exc)[:300]}", screenshot=walk._shot("driver-error"))


def refresh_community(page, url: str, *, email: str | None, password: str | None,
                      fetch_code: Callable[[datetime], str | None] | None = None,
                      screenshot_dir: str | None = None,
                      now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> EgoJoinResult:
    """Re-login one already-joined community and return its session cookies.

    Same walk as :func:`join_community`, stopped once the account is signed
    in. A page-level surprise comes back as ``driver_error``. Cookie values
    are on the result only; they are not logged.
    """
    walk = _Walk(page, url, email=email, password=password, fetch_code=fetch_code,
                 answer_profile=None, screenshot_dir=screenshot_dir, now=now)
    try:
        return walk.refresh()
    except Exception as exc:  # noqa: BLE001 - one host must not kill the sweep
        logger.warning("session refresh on %s failed: %s", url, type(exc).__name__)
        return EgoJoinResult(status="driver_error",
                             detail=f"Driver error: {type(exc).__name__}.",
                             screenshot=walk._shot("refresh-driver-error"))
