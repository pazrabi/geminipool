"""Pool mixin: accounts, egress ports and models."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from typing import Any

import agent_mcp
from pool_rules import ACCOUNT_ROLES, CODEX_DEFAULT_MODEL, CODEX_MODEL_PREFIX, account_roles

log = logging.getLogger("pool")
MODEL_TTL = 60
MODEL_RETRY_TTL = 15


class AccountsMixin:
    def list_accounts(self) -> list[dict[str, Any]]:
        conn = self._db()
        rows = conn.execute(
            "SELECT a.*, q.checked_at AS quota_checked_at, q.ok AS quota_ok, q.output AS quota_text"
            " FROM accounts a LEFT JOIN quota q ON q.account_id = a.id ORDER BY a.id"
        ).fetchall()
        pauses: dict[str, dict[str, float]] = {}
        for row in conn.execute("SELECT * FROM quota_pauses WHERE paused_until > ?", (time.time(),)):
            pauses.setdefault(row["account_id"], {})[row["quota_group"]] = row["paused_until"]
        conn.close()
        accounts = [dict(r) for r in rows]
        for acc in accounts:
            acc["provider"] = "codex" if self.is_codex(acc["id"]) else "agy"
            acc["model"] = self._model_for(acc["id"])
            acc["logged_in"] = self.login_present(acc["id"])
            acc["email"] = self._account_email(acc["id"], acc["quota_text"])
            acc["egress"] = self._egress_label(acc["id"])
            acc["quota_pauses"] = pauses.get(acc["id"], {})
        return accounts

    # ---- account management ---------------------------------------------

    def _egress_label(self, account_id: str) -> dict[str, Any]:
        proxy = str(self.accounts_cfg.get(account_id, {}).get("proxy") or "")
        m = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/?", proxy)
        if m:
            return {"mode": "own_ipv6", "port": int(m.group(1))}
        if proxy:
            return {"mode": "external_proxy", "host": proxy.split("@")[-1].split("//")[-1]}
        return {"mode": "server_ip"}

    def is_codex(self, account_id: str) -> bool:
        return self.accounts_cfg.get(account_id, {}).get("provider") == "codex"

    def login_present(self, account_id: str) -> bool:
        """Check for the CLI's stored login in the account profile."""
        if self.is_codex(account_id):
            return (self.profiles / account_id / ".codex" / "auth.json").is_file()
        return (self.profiles / account_id / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_file()

    def _account_email(self, account_id: str, quota_text: str | None = None) -> str | None:
        """Return the email reported by the provider for this profile."""
        if self.is_codex(account_id):
            if not self.login_present(account_id):
                return None
            try:
                snapshot = json.loads(quota_text or "{}")
            except ValueError:
                return None
            email = snapshot.get("email") if isinstance(snapshot, dict) else None
            return email if isinstance(email, str) and email else None
        path = self.profiles / account_id / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        try:
            login = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        email = login.get("id_token_email") if isinstance(login, dict) else None
        return email.strip() if isinstance(email, str) and email.strip() else None

    def _save_accounts(self) -> None:
        path = self.data / "accounts.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(list(self.accounts_cfg.values()), indent=2, ensure_ascii=False))
        tmp.chmod(0o600)
        tmp.replace(path)

    def add_account(self, account_id: str, role: str = "developer") -> dict[str, Any]:
        """Register a new agent live. It takes no tasks until its Google login is done (see scripts/add_account.sh)."""
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,15}", account_id or ""):
            raise ValueError("id must be 1-16 characters: lowercase letters, digits, - or _, starting with a letter")
        if role not in ACCOUNT_ROLES:
            raise ValueError(f"role must be one of {', '.join(ACCOUNT_ROLES)}")
        with self._cfg_lock:
            if account_id in self.accounts_cfg:
                raise ValueError(f"account {account_id} already exists")
            self.accounts_cfg[account_id] = {"id": account_id, "role": role}
            if self.egress:
                self.accounts_cfg[account_id]["proxy"] = f"http://127.0.0.1:{self._next_egress_port()}"
            (self.profiles / account_id).mkdir(parents=True, exist_ok=True)
            self._save_accounts()
            self._sync_accounts()
        try:
            agent_mcp.sync_profile(self.profiles / account_id, agent_mcp.load(self.data))
        except (OSError, ValueError) as exc:
            log.error("MCP servers for %s not written: %s", account_id, exc)
        return next(a for a in self.list_accounts() if a["id"] == account_id)

    def _next_egress_port(self) -> int:
        """A port above every one ever handed out, so a removed agent's address is never given to someone else."""
        state = self.data / "egress_ports.json"
        try:
            last = int(json.loads(state.read_text()).get("last", 3100))
        except (OSError, ValueError):
            last = 3100
        for cfg in self.accounts_cfg.values():
            m = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/?", str(cfg.get("proxy") or ""))
            if m:
                last = max(last, int(m.group(1)))
        port = last + 1
        if port > 3999:
            raise ValueError("no free egress ports left")
        state.write_text(json.dumps({"last": port}))
        return port

    def set_account_enabled(self, account_id: str, enabled: bool) -> dict[str, Any]:
        with self._cfg_lock:
            if account_id not in self.accounts_cfg:
                raise ValueError("unknown account")
            self.accounts_cfg[account_id]["enabled"] = bool(enabled)
            self._save_accounts()
            self._sync_accounts()
        return next(a for a in self.list_accounts() if a["id"] == account_id)

    def set_account_role(self, account_id: str, role: str) -> dict[str, Any]:
        if role not in ACCOUNT_ROLES:
            raise ValueError(f"role must be one of {', '.join(ACCOUNT_ROLES)}")
        with self._cfg_lock:
            if account_id not in self.accounts_cfg:
                raise ValueError("unknown account")
            self.accounts_cfg[account_id]["role"] = role
            self._save_accounts()
            self._sync_accounts()
        return next(a for a in self.list_accounts() if a["id"] == account_id)

    def remove_account(self, account_id: str) -> None:
        """Forget an agent and delete its profile (its Google login). Refused while it is working."""
        with self._cfg_lock:
            if account_id not in self.accounts_cfg:
                raise ValueError("unknown account")
            conn = self._db()
            try:
                row = conn.execute("SELECT busy_task FROM accounts WHERE id = ?", (account_id,)).fetchone()
                if row is not None and row["busy_task"]:
                    raise ValueError("the account is running a task; wait for it to finish")
                conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
                conn.execute("DELETE FROM quota WHERE account_id = ?", (account_id,))
                conn.execute("DELETE FROM quota_pauses WHERE account_id = ?", (account_id,))
            finally:
                conn.close()
            del self.accounts_cfg[account_id]
            self._models_cache.pop(account_id, None)
            self._save_accounts()
            shutil.rmtree(self.profiles / account_id, ignore_errors=True)

    def _model_for(self, account_id: str) -> str | None:
        """Model pinned for this account (accounts.json "model"), else the global AGY_MODEL, else None = agy default."""
        pinned = self.accounts_cfg.get(account_id, {}).get("model")
        return pinned or (None if self.is_codex(account_id) else os.environ.get("AGY_MODEL")) or None

    def list_models(self, account_id: str, *, refresh: bool = False) -> dict[str, Any]:
        """Models agy offers to this account. Blocking: call from a worker thread."""
        if account_id not in self.accounts_cfg:
            raise ValueError("unknown account")
        models, error = self._account_models(account_id, refresh=refresh)
        return {"account_id": account_id, "ok": error is None, "models": models,
                "text": error or "\n".join(f"{mid}\t{name}" for mid, name in models.items())}

    def _account_models(self, account_id: str, *, refresh: bool = False) -> tuple[dict[str, str], str | None]:
        with self._cfg_lock:
            lock = self._model_locks.setdefault(account_id, threading.Lock())
        with lock:
            with self._cfg_lock:
                cfg = self.accounts_cfg.get(account_id)
                if cfg is None:
                    return {}, "unknown account"
                codex = self.is_codex(account_id)
                if self.models_lister is None:
                    return {}, "model list is not available"
                if self.require_login and not self.login_present(account_id):
                    self._models_cache.pop(account_id, None)
                    return {}, "Войдите в Codex через ChatGPT" if codex else "Google login required"
                cached = self._models_cache.get(account_id)
                if cached is not None and not refresh:
                    checked, models, error = cached
                    if time.monotonic() - checked < (MODEL_RETRY_TTL if error else MODEL_TTL):
                        return models, error
                env = self._agent_env(account_id)
            try:
                ok, output = self.models_lister(env)
            except OSError:
                ok, output = False, ""
            models = {CODEX_DEFAULT_MODEL: "Codex (модель аккаунта)"} if codex else {}
            if ok:
                for line in output.splitlines():
                    fields = [part.strip() for part in line.split("\t")]
                    if (len(fields) == 2 and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", fields[0])
                            and fields[1] and fields[0].startswith(CODEX_MODEL_PREFIX) == codex):
                        models[fields[0]] = fields[1]
            provider = "Codex" if codex else "agy"
            error = None if ok and models else f"could not load models from {provider}"
            with self._cfg_lock:
                if self.accounts_cfg.get(account_id) is not cfg:
                    return {}, "account changed; refresh the list"
                self._models_cache[account_id] = time.monotonic(), models, error
            return models, error

    def _model_accounts(self) -> list[dict[str, Any]]:
        return [a for a in self.list_accounts() if a["enabled"] and a["state"] != "auth_error"
                and (not self.require_login or a["logged_in"])]

    def model_inventory(self) -> dict[str, dict[str, Any]]:
        """Union of live account catalogs with the roles/accounts that can run each model."""
        inventory: dict[str, dict[str, Any]] = {}
        for acc in self._model_accounts():
            models, _ = self._account_models(acc["id"])
            for mid, name in models.items():
                model = inventory.setdefault(mid, {"name": name, "accounts": []})
                model["accounts"].extend({"id": acc["id"], "role": role} for role in account_roles(acc["role"]))
        return inventory

    def model_catalog(self) -> dict[str, str]:
        return {mid: m["name"] for mid, m in self.model_inventory().items()}

    def _check_model(self, model: str, role: str, *, scratch: bool = False) -> None:
        if self.models_lister is None:
            return
        roles = {role}
        if scratch and role == "developer" and self.reviewers_take_scratch:
            roles.add("reviewer")
        catalog: set[str] = set()
        unknown = False
        for acc in self._model_accounts():
            if (acc["provider"] == "codex") != model.startswith(CODEX_MODEL_PREFIX):
                continue
            if roles.intersection(account_roles(acc["role"])):
                models, error = self._account_models(acc["id"])
                if model in models:
                    return
                catalog.update(models)
                unknown |= error is not None
        if unknown:
            raise ValueError(f"could not confirm model '{model}' for role '{role}'; retry after refreshing the model lists")
        available = ", ".join(sorted(catalog)) or "none"
        raise ValueError(f"model '{model}' is not available for role '{role}'. Available: {available}")

    def set_model(self, account_id: str, model: str | None) -> dict[str, Any]:
        """Pin a model for one account (None = agy default) and persist it to accounts.json."""
        if model:
            models, error = self._account_models(account_id)
            if error:
                raise ValueError(error)
            if model not in models:
                raise ValueError(f"model '{model}' is not available on account '{account_id}'")
        with self._cfg_lock:
            if account_id not in self.accounts_cfg:
                raise ValueError("unknown account")
            if model:
                self.accounts_cfg[account_id]["model"] = model
            else:
                self.accounts_cfg[account_id].pop("model", None)
            self._save_accounts()
        return {"account_id": account_id, "model": self._model_for(account_id)}
