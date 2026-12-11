"""The ``link`` and ``unlink`` commands (docs/interface.md, link and unlink).

Both need a human actor (exit 2 ``human_only``), are refused in the phases ``pending`` and
``applying`` (exit 20 ``not_active``), take the ticket lease, support ``--dry-run`` (the read calls
of forgectl are made, nothing is written) and are idempotent. ``link`` never posts a ticket
comment and asks no question: a human typed the reference. The checks and the writes are those of
``linking`` (``Linker.link``), with the manual tier: it counts and lands whatever its base chain.
Everything ``forgectl show`` prints is untrusted and judged before anything is written.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Final

from . import discovery, durations, linking, outbox, readside, workstore
from .audit import Attempt
from .gateway import LowerFailure
from .linking import Linker, WhoAmI
from .prlist import PR_ID_RE, BadOutput, PrItem, facts_of
from .readside import resolve_one
from .sanitize import sanitize_text
from .start import Failure, Services, StartOutput
from .statedir import StateError

LEASE_WAIT_SECONDS: Final = 30.0
INACTIVE: Final = ("pending", "applying")


@dataclass(frozen=True)
class LinkRequest:
    key: str
    pr: str
    dry_run: bool = False


def _refused(why: str, message: str) -> Failure:
    return Failure.own(20, "refused", message, reason="not_linkable", details={"why": why})


class _Base:
    def __init__(self, services: Services, request: LinkRequest) -> None:
        assert services.store is not None and services.leases is not None
        self.svc = services
        self.req = request
        self.store = services.store
        self.conn = services.store.conn
        self.lease: Any = None
        self.work_id = ""

    # --- driver ---------------------------------------------------------------------------------

    def run(self) -> StartOutput:
        try:
            output = self._run()
        except Failure as exc:
            exc.after_print = self.finish
            raise
        except BaseException:
            self._drop_lease()
            raise
        output.after_print = self.finish
        return output

    def finish(self) -> None:
        """After printing: deliver the outbox rows this command wrote, then release the lease."""
        try:
            if self.lease is not None and not self.req.dry_run:
                outbox.deliver(self.store, self.svc.hooks, self.lease)
        finally:
            self._drop_lease()

    def _drop_lease(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()

    def _run(self) -> StartOutput:
        if not self.svc.human:
            raise Failure.own(
                2,
                "invalid_argument",
                f"{self.name} needs a human actor",
                reason="human_only",
            )
        self.work_id = resolve_one(self.conn, self.req.key)
        if not self.req.dry_run:
            assert self.svc.leases is not None
            self.lease = self.svc.leases.acquire("ticket", self.work_id, timeout=LEASE_WAIT_SECONDS)
        item = workstore.load_item(self.conn, self.work_id)
        if item is None:
            raise Failure.own(10, "not_found", "no such work item")
        phase = str(item["phase"])
        if phase in INACTIVE:
            raise Failure.own(
                20,
                "refused",
                f"{self.name} is not possible while the item is {phase}",
                reason="not_active",
                details={"phase": phase},
            )
        return self._apply(item)

    name = "link"

    def _apply(self, item: sqlite3.Row) -> StartOutput:
        raise NotImplementedError

    # --- helpers --------------------------------------------------------------------------------

    def _linker(self) -> Linker:
        gateway = self.svc.gateway
        return Linker(
            conn=self.conn,
            transaction=lambda: self.store.transaction(self.lease),
            gateway=gateway,
            forge=discovery.Forge(gateway),
            whoami=WhoAmI(gateway),
            config=self.svc.config.data,
            actor=self.svc.actor,
            decision_ids=self.svc.decision_ids,
            state_dir=self.svc.state_dir,
        )

    def _find(self, ref: str | None, typed: str) -> sqlite3.Row | None:
        cursor = self.conn.execute("SELECT * FROM links WHERE work_id = ?", (self.work_id,))
        cursor.row_factory = sqlite3.Row
        for row in cursor.fetchall():
            if str(row["pr_id"]) == typed:
                return row
            if ref is not None and (linking.normalize_ref(row["url"]) or "").casefold() == (
                ref.casefold()
            ):
                return row
        return None

    def _link_object(self, pr_id: str) -> dict[str, Any] | None:
        for entry in readside.link_objects(self.conn, self.work_id):
            if entry["pr_id"] == pr_id:
                return entry
        return None


class Link(_Base):
    name = "link"

    def _apply(self, item: sqlite3.Row) -> StartOutput:
        ref = linking.normalize_ref(self.req.pr)
        if ref is None:
            raise Failure.own(
                2,
                "invalid_argument",
                "PR is not a pull request URL or host/<full project path>#N",
                reason="bad_reference",
            )
        existing = self._find(ref, "")
        if existing is not None and existing["state"] in ("linked", "missing"):
            return self._output(item, str(existing["pr_id"]), changed=False, promoted=False)
        repos = {r.casefold() for r in discovery.board_repos(self.svc.config.data, item["board"])}
        if linking.ref_host(ref) not in {r.split("/", 1)[0] for r in repos}:
            raise _refused("repo_not_mapped", "the host of the pull request is not mapped")
        shown = self._show(ref)
        if shown.repo.casefold() not in repos:
            raise _refused("repo_not_mapped", "the repository is not mapped by the board")
        if shown.is_fork is not False:
            raise _refused("fork", "the pull request comes from a fork")
        why = WhoAmI(self.svc.gateway).why(shown)
        if why is not None:
            raise _refused(why, "the pull request is not authored by your account")
        linker = self._linker()
        if linker.linked_elsewhere(self.work_id, shown.pr_id):
            raise _refused("linked_elsewhere", "the pull request is linked to another work item")
        promoted = existing is not None and existing["state"] == "candidate"
        if self.req.dry_run:
            return self._output(item, shown.pr_id, changed=True, promoted=promoted, shown=shown)
        try:
            written = linker.link(item, shown, tier="manual")
        except StateError as exc:
            raise Failure.own(
                1, "internal", "the audit log cannot be written", reason=exc.reason or "state_io"
            ) from exc
        if written == "linked_elsewhere":  # another work item linked it since the check above
            raise _refused("linked_elsewhere", "the pull request is linked to another work item")
        with self.store.transaction(self.lease) as conn:
            linking.reconcile_candidates(
                conn, self.work_id, actor=self.svc.actor, state_dir=self.svc.state_dir
            )
        fresh = workstore.load_item(self.conn, self.work_id)
        assert fresh is not None
        return self._output(fresh, shown.pr_id, changed=True, promoted=promoted)

    def _show(self, ref: str) -> PrItem:
        try:
            shown = discovery.Forge(self.svc.gateway).show(ref)
        except LowerFailure as exc:
            raise Failure.from_lower(exc) from exc
        except BadOutput as exc:
            raise Failure.own(
                12,
                "lower_failed",
                "forgectl printed an answer that cannot be used",
                tool="forgectl",
            ) from exc
        if shown is None:
            raise _refused("not_found", "the pull request does not exist")
        if linking.ref_host(ref) != discovery.host_of(shown.repo) or linking.ref_number(
            shown.pr
        ) != linking.ref_number(ref):
            raise _refused("not_found", "forgectl showed another pull request than asked")
        return shown

    def _output(
        self,
        item: sqlite3.Row,
        pr_id: str,
        *,
        changed: bool,
        promoted: bool,
        shown: PrItem | None = None,
    ) -> StartOutput:
        link = self._link_object(pr_id)
        if link is None or (shown is not None and self.req.dry_run):
            assert shown is not None
            link = {
                "pr_id": shown.pr_id,
                "repo_id": shown.repo_id,
                "pr": shown.pr,
                "repo": shown.repo,
                "tier": "manual",
                "state": "linked",
                "counts": True,
                "label_synced": False,
                "facts": facts_of(shown, activity_at=shown.updated_at),
                "linked_at": durations.format_ts(durations.now()),
            }
        data = {
            "work": str(item["id"]),
            "link": link,
            "changed": changed,
            "promoted": promoted,
            "applied": [],
            "dry_run": self.req.dry_run,
        }
        word = (
            "would link"
            if self.req.dry_run and changed
            else "linked"
            if changed
            else "already linked"
        )
        return StartOutput(0, data, [sanitize_text(f"{word} {link['pr']} to {item['key']}")])


class Unlink(_Base):
    name = "unlink"

    def _apply(self, item: sqlite3.Row) -> StartOutput:
        typed = self.req.pr
        ref = linking.normalize_ref(typed)
        if ref is None and PR_ID_RE.fullmatch(typed) is None:
            raise Failure.own(
                2,
                "invalid_argument",
                "PR is not a pull request URL, host/<full project path>#N or a pull request id",
                reason="bad_reference",
            )
        row = self._find(ref, typed)
        if row is None:
            return self._output(item, None, changed=False, ignored=False)
        pr_id = str(row["pr_id"])
        state = str(row["state"])
        if state == "ignored":
            return self._output(item, pr_id, changed=False, ignored=True)
        if self.req.dry_run:
            return self._output(item, pr_id, changed=True, ignored=True)
        attempt = Attempt.begin(
            self.svc.state_dir,
            actor=self.svc.actor,
            decision_id=list(self.svc.decision_ids),
            target=self.work_id,
            action="unlink",
            inputs={"work_id": self.work_id, "pr_id": pr_id},
        )
        # a link of an item with an agent may carry the label (a crash or a failed call can leave
        # it): ``label_synced`` stays set as the marker until the removal succeeded
        label_pending = state in ("linked", "missing") and linking.agent_id_of(item) is not None
        try:
            with self.store.transaction(self.lease) as conn:
                conn.execute(
                    "UPDATE links SET state = 'ignored', counts = 0, "
                    "label_synced = CASE WHEN ? THEN 1 ELSE label_synced END "
                    "WHERE work_id = ? AND pr_id = ?",
                    (int(label_pending), self.work_id, pr_id),
                )
                linking.recompute_counts(conn, self.work_id)
                if state in ("linked", "missing"):
                    linking.enqueue_post_link(
                        conn,
                        item,
                        "unlink",
                        pr_id,
                        actor=self.svc.actor,
                        decision_ids=self.svc.decision_ids,
                        state_dir=self.svc.state_dir,
                    )
                linking.reconcile_candidates(
                    conn, self.work_id, actor=self.svc.actor, state_dir=self.svc.state_dir
                )
        except BaseException:
            linking._finish(attempt, "failed", False)  # pyright: ignore[reportPrivateUsage]
            raise
        removed = True
        if label_pending and row["url"]:
            removed = self._linker().remove_label(item, str(row["url"]), attempt, pr_id=pr_id)
        linking._finish(  # pyright: ignore[reportPrivateUsage]
            attempt, "ok" if removed else "partial", True, None if removed else "label_failed"
        )
        fresh = workstore.load_item(self.conn, self.work_id)
        assert fresh is not None
        return self._output(fresh, pr_id, changed=True, ignored=True)

    def _output(
        self, item: sqlite3.Row, pr_id: str | None, *, changed: bool, ignored: bool
    ) -> StartOutput:
        data = {
            "work": str(item["id"]),
            "pr_id": pr_id,
            "changed": changed,
            "ignored": ignored,
            "dry_run": self.req.dry_run,
        }
        word = (
            "would unlink"
            if self.req.dry_run and changed
            else "unlinked"
            if changed
            else "nothing to unlink"
        )
        return StartOutput(0, data, [sanitize_text(f"{word} on {item['key']}")])
