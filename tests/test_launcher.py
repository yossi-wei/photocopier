"""Reporting of the scheduled launcher, scripts/photocopier-run.sh.

The email is the user's only signal from an unattended run, so a failed send must leave a
trace in the run log and must not suppress the next attempt, and a phone that has gone quiet
must be named in the summary. Each test states what the user
needs. Nothing here touches the real installation: every path lives under tmp_path, and HOME
points there too.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from .conftest import FAKE_RCLONE, populate

REPO = Path(__file__).resolve().parent.parent
LAUNCHER = REPO / "scripts" / "photocopier-run.sh"
CAMERA_ROLL = "Camera Roll"
PHONE_2 = "Pictures/Camera Roll"
PHONE_3 = "Phone 3/Camera Roll"
VIDEO = "VID_20261116_093000.mp4"
# Makes rclone's copy of this file fail, so ingest reports a failure on every pass.
FAIL_VIDEO_COPY = {"FAKE_RCLONE_FAIL_ON": VIDEO}
HOME_ROUTER_ADDR = "192.168.1.1"
HOME_MAC = "3c:52:a1:00:12:7f"
OTHER_MAC = "00:11:22:33:44:55"
AWAY_ROUTER = "192.168.36.1"
# The share is set up and the home router is known. One mount round, so a failed mount does
# not wait out the retry pause.
NAS_ONLY = {"NAS_URL": "smb://nas.example/media", "NAS_MOUNT_TRIES": "1"}
NAS_ENV = {**NAS_ONLY, "HOME_ROUTER": HOME_ROUTER_ADDR}


class Pass:
    """One scheduled pass of scripts/photocopier-run.sh inside a temp sandbox."""

    def __init__(self, tmp_path: Path, remote_root: Path, spool_root: Path) -> None:
        self.root = tmp_path
        self.state = tmp_path / "state"
        self.lock = tmp_path / "lock" / "lock"
        self.nas = tmp_path / "nas"
        self.notify_log = tmp_path / "notify.log"
        self.remote_root = remote_root
        self.cfg = tmp_path / "config.toml"
        self.cfg.write_text(
            f"""
[spool]
path = "{spool_root}"
cap_gb = 1

[destination]
photos_root = "{self.nas}/photos"
video_root = "{self.nas}/video"
mount_point = "{self.nas}"

[rclone]
remote = "onedrive"
binary = "{FAKE_RCLONE}"
transfers = 2

[[source]]
id = "phone-1"
path = "{CAMERA_ROLL}"
suffix = "phone-1"

[[source]]
id = "phone-2"
path = "{PHONE_2}"
suffix = "phone-2"
""",
            encoding="utf-8",
        )
        self.spool = spool_root
        self.bin = tmp_path / "photocopier"
        python, cfg = shlex.quote(sys.executable), shlex.quote(str(self.cfg))
        self.bin.write_text(
            f'#!/bin/sh\nexec {python} -m photocopier -c {cfg} "$@"\n',
            encoding="utf-8",
        )
        self.bin.chmod(0o755)
        self.notify = tmp_path / "notify.sh"
        self.set_notify(ok=True)
        # The launcher wraps each step in macOS's caffeinate, which Linux runners lack.
        self.shims = tmp_path / "shims"
        self.shims.mkdir()
        (self.shims / "caffeinate").write_text(
            "#!/bin/sh\n"
            'while [ "${1#-}" != "$1" ]; do shift; done\n'
            'exec "$@"\n',
            encoding="utf-8",
        )
        (self.shims / "caffeinate").chmod(0o755)
        # The launcher asks pmset how the Mac is powered and woken, and sysctl when it last
        # woke. A real Mac answers differently by the minute, so a shim answers from files.
        self.power_file = tmp_path / "pmset-batt"
        self.caps_file = tmp_path / "pmset-systemstate"
        self.wake_file = tmp_path / "waketime"
        self.wake_ticks = tmp_path / "wake-ticks"
        (self.shims / "pmset").write_text(
            "#!/bin/sh\n"
            f'case "$*" in\n'
            f'  "-g batt") cat {shlex.quote(str(self.power_file))} ;;\n'
            f'  "-g systemstate") cat {shlex.quote(str(self.caps_file))} ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        (self.shims / "sysctl").write_text(
            "#!/bin/sh\n"
            f'f={shlex.quote(str(self.wake_file))}\n'
            'n=$(cat "$f" 2>/dev/null || echo 1000)\n'
            'echo "{ sec = $n, usec = 0 } Thu Jan  1 00:00:00 2026"\n'
            # Each answer moves the wake time on, as a sleep and wake between two calls would.
            f'[ -e {shlex.quote(str(self.wake_ticks))} ] && echo $((n + 1)) > "$f"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        for shim in ("pmset", "sysctl"):
            (self.shims / shim).chmod(0o755)
        # The network and the share also answer from files: set_network says where the Mac is,
        # `mounted` says whether the share is there, and `mount_ok` says whether a mount works.
        self.net = tmp_path / "net"
        self.net.mkdir()
        self.mounted = tmp_path / "share-mounted"
        self.mount_ok = tmp_path / "mount-succeeds"
        self.mount_log = tmp_path / "mount.log"
        self.ipconfig_absent = self.net / "ipconfig-absent"
        self._shim(
            "mount",
            "if [ -e @MOUNTED@ ]; then "
            'echo "//nas.example/media on $NAS_MOUNT (smbfs, nodev)"; fi\n',
        )
        self._shim(
            "osascript",
            'echo "$*" >> @MOUNT_LOG@\nif [ -e @MOUNT_OK@ ]; then touch @MOUNTED@; fi\n',
        )
        self._shim("dscacheutil", 'echo "ip_address: 192.168.1.50"\n')
        self._shim("ifconfig", "cat @NET@/ifaces\n")
        self._shim(
            "ipconfig",
            "if [ -e @ABSENT@ ]; then echo 'ipconfig: command not found' >&2; exit 127; fi\n"
            "cat @NET@/router.$2 2>/dev/null || exit 1\n",
        )
        self._shim(
            "arp",
            "mac=$(awk -v ip=\"$2\" '$1 == ip { print $2; exit }' @NET@/arp 2>/dev/null)\n"
            'if [ -n "$mac" ]; then echo "? ($2) at $mac on en0 ifscope [ethernet]"; '
            'else echo "? ($2) -- no entry"; fi\n',
        )
        self.set_power(battery=False, dark_wake=False)

    def _shim(self, name: str, script: str) -> None:
        """Write a PATH shim. @NAME@ stands for the quoted path of the file of that name."""
        paths = {"MOUNTED": self.mounted, "MOUNT_OK": self.mount_ok, "MOUNT_LOG": self.mount_log,
                 "NET": self.net, "ABSENT": self.ipconfig_absent}
        for key, path in paths.items():
            script = script.replace(f"@{key}@", shlex.quote(str(path)))
        (self.shims / name).write_text("#!/bin/sh\n" + script, encoding="utf-8")
        (self.shims / name).chmod(0o755)

    def set_network(self, *, router: str | None, mac: str | None = None) -> None:
        """Answer as a Mac would. en0 has DHCP router `router` (none means no network), and
        `mac` is the MAC the ARP table gives the home router's address, if it has one."""
        (self.net / "ifaces").write_text("lo0 gif0 en0 utun3\n", encoding="utf-8")
        for path in self.net.glob("router.*"):
            path.unlink()
        if router is not None:
            (self.net / "router.en0").write_text(f"{router}\n", encoding="utf-8")
        arp = self.net / "arp"
        if mac is None:
            arp.unlink(missing_ok=True)
        else:
            arp.write_text(f"{HOME_ROUTER_ADDR} {mac}\n", encoding="utf-8")

    def set_power(self, *, battery: bool, dark_wake: bool) -> None:
        source = "Battery Power" if battery else "AC Power"
        self.power_file.write_text(
            f"Now drawing from '{source}'\n -InternalBattery-0 (id=1)\t77%; discharging\n",
            encoding="utf-8",
        )
        caps = "CPU Network" if dark_wake else "CPU Graphics Audio Network"
        self.caps_file.write_text(
            f"Current System Capabilities are: {caps} \nCurrent Power State: 4\n",
            encoding="utf-8",
        )

    def set_notify(self, ok: bool) -> None:
        tail = "" if ok else "exit 1\n"
        self.notify.write_text(
            "#!/bin/sh\n"
            f'{{ echo "=== SUBJECT: $1"; echo "$2"; }} >> {shlex.quote(str(self.notify_log))}\n'
            + tail,
            encoding="utf-8",
        )
        self.notify.chmod(0o755)

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": f"{self.shims}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.root),
            "PYTHONPATH": str(REPO),
            "FAKE_RCLONE_ROOT": str(self.remote_root),
            "PHOTOCOPIER_BIN": str(self.bin),
            "PHOTOCOPIER_CONFIG": str(self.cfg),
            "PHOTOCOPIER_SPOOL": str(self.spool),
            "NAS_MOUNT": str(self.nas),
            "NAS_URL": "",
            "STATE_DIR": str(self.state),
            "NAS_JOBS_LOCK": str(self.lock),
            "NOTIFY_CMD": str(self.notify),
        }
        env.update(extra or {})
        return env

    def run(self, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(LAUNCHER)],
            env=self.env(extra),
            capture_output=True,
            text=True,
            timeout=300,
        )

    def run_log(self) -> str:
        logs = sorted(self.state.glob("run-*.log"))
        return "\n".join(path.read_text(encoding="utf-8") for path in logs)

    def subjects(self) -> list[str]:
        if not self.notify_log.exists():
            return []
        return [
            line.removeprefix("=== SUBJECT: ")
            for line in self.notify_log.read_text(encoding="utf-8").splitlines()
            if line.startswith("=== SUBJECT: ")
        ]

    def bodies(self) -> str:
        return self.notify_log.read_text(encoding="utf-8") if self.notify_log.exists() else ""

    def set_summary_date(self, value: date) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "summary-date").write_text(value.isoformat() + "\n", encoding="utf-8")

    def next_day_summary(self, extra: dict[str, str] | None = None) -> str:
        """Run the first pass of a new day and return the email it sent."""
        self.set_summary_date(date.today() - timedelta(days=1))
        mark = len(self.bodies())
        self.run(extra)
        return self.bodies()[mark:]

    def edit_config(self, old: str, new: str) -> None:
        text = self.cfg.read_text(encoding="utf-8")
        assert old in text, f"setup: {old!r} is not in the config"
        self.cfg.write_text(text.replace(old, new), encoding="utf-8")


@pytest.fixture
def scheduled(tmp_path: Path, remote_root: Path, spool_root: Path) -> Pass:
    populate(remote_root / CAMERA_ROLL, {VIDEO: 100})
    populate(remote_root / PHONE_2, {"PXL_20261101_021009424.jpg": 100})
    return Pass(tmp_path, remote_root, spool_root)


def days_ago(days: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


def backdate_source(ledger_path: Path, source_id: str, days: int) -> None:
    """Make a source look as it does after its phone stops uploading: every file delivered,
    the newest uploaded to OneDrive and ingested `days` ago. Delivered rows keep the
    undelivered backlog empty."""
    when = days_ago(days).isoformat(timespec="seconds")
    with closing(sqlite3.connect(ledger_path)) as conn:
        conn.execute(
            "UPDATE items SET state = 'delivered', src_modtime = ?, ingested_at = ? "
            "WHERE source_id = ?",
            (when.replace("+00:00", "Z"), when, source_id),
        )
        conn.commit()


def backdate_backlog(ledger_path: Path, days: int) -> None:
    """Make the undelivered files as old as a copy ingested `days` ago, never sent to the NAS."""
    when = days_ago(days).isoformat(timespec="seconds")
    with closing(sqlite3.connect(ledger_path)) as conn:
        cursor = conn.execute(
            "UPDATE items SET ingested_at = ? WHERE state IN ('ingested', 'processed')", (when,)
        )
        conn.commit()
    assert cursor.rowcount > 0, "setup: the first pass left no undelivered files"


def add_silent_phone_3(p: Pass, remote_root: Path) -> None:
    """Configure a second phone that will go silent, so a summary that must name a silent
    phone is also checked for naming the wrong one. Call before the first pass."""
    populate(remote_root / PHONE_3, {"IMG_20261101_120000.jpg": 100})
    p.cfg.write_text(
        p.cfg.read_text(encoding="utf-8")
        + f'\n[[source]]\nid = "phone-3"\npath = "{PHONE_3}"\nsuffix = "phone-3"\n',
        encoding="utf-8",
    )


def assert_once_above_status(email: str, line: str) -> None:
    """The warning is a whole line exactly once, above the STATUS block. STATUS pastes status
    output, so a second copy there would show the operator the same warning twice."""
    lines = email.splitlines()
    copies = [i for i, text in enumerate(lines) if text == line]
    assert len(copies) == 1, f"expected {line!r} once, found {len(copies)} time(s):\n{email}"
    assert "STATUS" in lines, f"the summary has no STATUS block:\n{email}"
    assert copies[0] < lines.index("STATUS"), f"{line!r} sits below STATUS:\n{email}"


class TestLauncherFailureReporting:
    def test_failed_email_send_is_written_to_the_run_log(self, scheduled: Pass) -> None:
        scheduled.set_notify(ok=False)
        scheduled.run()
        log = scheduled.run_log()
        assert re.search(r"(email|notif|summary).*(fail|not sent|could not)", log, re.IGNORECASE), (
            "a summary that could not be sent leaves no trace in the run log; "
            f"log was: {log!r}"
        )

    def test_failed_failure_email_is_not_recorded_as_sent(self, scheduled: Pass) -> None:
        scheduled.set_summary_date(date.today())
        scheduled.set_notify(ok=False)
        scheduled.run(FAIL_VIDEO_COPY)
        assert any("failed" in s for s in scheduled.subjects()), (
            "setup error: the failing pass never tried to send a failure email"
        )
        last_failure = scheduled.state / "last-failure"
        assert not last_failure.exists(), (
            "the failure email never left, yet last-failure was written, so the next 24 hours "
            "of identical failures are suppressed"
        )


class TestLauncherSilentSource:
    def test_source_with_no_new_files_for_days_is_not_reported_as_ok(
        self, scheduled: Pass, remote_root: Path
    ) -> None:
        scheduled.run()
        assert scheduled.subjects(), "the first pass of the day should send the summary"
        backdate_source(scheduled.spool / "ledger.db", "phone-2", days=16)
        stamp = date.today().strftime("%Y%m%d")
        populate(remote_root / CAMERA_ROLL, {f"VID_{stamp}_090000.mp4": 100})
        email = scheduled.next_day_summary()
        assert scheduled.subjects()[-1].endswith("needs attention"), email
        assert_once_above_status(email, "WARNING: phone-2 has sent nothing for 16 days.")
        assert "WARNING: phone-1" not in email, f"phone-1 uploaded today, yet:\n{email}"

    def test_source_quiet_for_less_than_the_limit_is_not_flagged(
        self, scheduled: Pass, remote_root: Path
    ) -> None:
        add_silent_phone_3(scheduled, remote_root)
        scheduled.run()
        backdate_source(scheduled.spool / "ledger.db", "phone-2", days=2)
        backdate_source(scheduled.spool / "ledger.db", "phone-3", days=16)
        email = scheduled.next_day_summary()
        assert scheduled.subjects()[-1].endswith("needs attention"), email
        assert "WARNING: phone-2" not in email, (
            "phone-2 sent its last file 2 days ago, inside the 7 day limit, "
            f"yet the summary names it:\n{email}"
        )
        assert_once_above_status(email, "WARNING: phone-3 has sent nothing for 16 days.")

    def test_configured_source_that_never_sent_a_file_is_named(
        self, tmp_path: Path, remote_root: Path, spool_root: Path
    ) -> None:
        populate(remote_root / CAMERA_ROLL, {VIDEO: 100})
        (remote_root / PHONE_2).mkdir(parents=True)
        p = Pass(tmp_path, remote_root, spool_root)
        p.run()
        email = p.bodies()
        assert p.subjects()[-1].endswith("needs attention"), email
        assert_once_above_status(email, "WARNING: phone-2 has never sent a file.")

    def test_malformed_limit_falls_back_to_the_default(self, scheduled: Pass) -> None:
        scheduled.run()
        backdate_source(scheduled.spool / "ledger.db", "phone-2", days=16)
        sent = len(scheduled.subjects())
        email = scheduled.next_day_summary({"SOURCE_SILENT_DAYS": "seven"})
        assert len(scheduled.subjects()) == sent + 1, (
            "SOURCE_SILENT_DAYS=seven stopped the launcher before it sent the daily summary"
        )
        assert_once_above_status(email, "WARNING: phone-2 has sent nothing for 16 days.")
        assert "SOURCE_SILENT_DAYS" in scheduled.run_log(), (
            "the launcher ignored a bad SOURCE_SILENT_DAYS without saying so in the run log"
        )

    def test_source_id_with_a_pipe_is_named(self, scheduled: Pass) -> None:
        scheduled.edit_config('id = "phone-2"', 'id = "pixel|2"')
        scheduled.run()
        backdate_source(scheduled.spool / "ledger.db", "pixel|2", days=16)
        email = scheduled.next_day_summary()
        assert_once_above_status(email, "WARNING: pixel|2 has sent nothing for 16 days.")

    def test_source_removed_from_the_config_is_not_named(
        self, scheduled: Pass, remote_root: Path
    ) -> None:
        add_silent_phone_3(scheduled, remote_root)
        scheduled.run()
        backdate_source(scheduled.spool / "ledger.db", "phone-2", days=16)
        backdate_source(scheduled.spool / "ledger.db", "phone-3", days=16)
        scheduled.edit_config(
            f'[[source]]\nid = "phone-2"\npath = "{PHONE_2}"\nsuffix = "phone-2"\n', ""
        )
        email = scheduled.next_day_summary()
        assert "WARNING: phone-2" not in email, (
            f"phone-2 was removed from config.toml, yet the summary still warns:\n{email}"
        )
        assert_once_above_status(email, "WARNING: phone-3 has sent nothing for 16 days.")

    def test_backfill_of_an_old_file_does_not_hide_silence(
        self, tmp_path: Path, remote_root: Path, spool_root: Path
    ) -> None:
        populate(remote_root / CAMERA_ROLL, {VIDEO: 100})
        recent = f"PXL_{days_ago(1):%Y%m%d}_100000000.jpg"
        old = f"PXL_{days_ago(20):%Y%m%d}_090000000.jpg"
        populate(remote_root / PHONE_2, {recent: 100, old: 100})
        uploaded = days_ago(20).timestamp()
        os.utime(remote_root / PHONE_2 / old, (uploaded, uploaded))
        p = Pass(tmp_path, remote_root, spool_root)
        p.edit_config(
            'suffix = "phone-2"', f'suffix = "phone-2"\ncutoff = "{days_ago(5).date()}"'
        )
        p.run()
        backdate_source(p.spool / "ledger.db", "phone-2", days=16)

        backfill = subprocess.run(
            [str(p.bin), "ingest", "--since", days_ago(30).date().isoformat()],
            env=p.env(), capture_output=True, text=True, timeout=300,
        )
        assert backfill.returncode == 0, backfill.stderr
        assert old in backfill.stdout or "ingested 1 file(s)" in backfill.stdout, (
            f"setup: the backfill should ingest the old file:\n{backfill.stdout}"
        )

        email = p.next_day_summary()
        assert_once_above_status(email, "WARNING: phone-2 has sent nothing for 16 days.")

    def test_silence_is_found_without_the_spool_variable(self, scheduled: Pass) -> None:
        scheduled.run()
        backdate_source(scheduled.spool / "ledger.db", "phone-2", days=16)
        scheduled.set_summary_date(date.today() - timedelta(days=1))
        env = {k: v for k, v in scheduled.env().items() if k != "PHOTOCOPIER_SPOOL"}
        mark = len(scheduled.bodies())
        subprocess.run(["bash", str(LAUNCHER)], env=env, capture_output=True, timeout=300)
        email = scheduled.bodies()[mark:]
        assert_once_above_status(email, "WARNING: phone-2 has sent nothing for 16 days.")


def hold_lock(p: Pass, holder: subprocess.Popen, *, job: str, started: str | None,
              hours_old: float = 0) -> None:
    """Leave the shared NAS lock as a job, or a crashed pass, would have left it."""
    p.lock.mkdir(parents=True)
    (p.lock / "pid").write_text(f"{holder.pid}\n", encoding="utf-8")
    (p.lock / "job").write_text(f"{job}\n", encoding="utf-8")
    if started is not None:
        (p.lock / "started").write_text(f"{started}\n", encoding="utf-8")
    when = time.time() - hours_old * 3600
    for path in [*p.lock.iterdir(), p.lock]:
        os.utime(path, (when, when))


def start_time(pid: int) -> str:
    out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                         text=True, env={**os.environ, "LC_ALL": "C"}, check=True).stdout
    return " ".join(out.split())


@pytest.fixture
def stranger() -> Iterator[subprocess.Popen]:
    """An unrelated live process, standing in for whatever took a crashed pass's pid."""
    proc = subprocess.Popen(["sleep", "120"])
    yield proc
    proc.kill()
    proc.wait()


@pytest.fixture
def live_pass(tmp_path: Path) -> Iterator[subprocess.Popen]:
    """A process whose command line looks like a running launcher pass."""
    script = tmp_path / "photocopier-run"
    script.write_text("sleep 120\n", encoding="utf-8")
    proc = subprocess.Popen(["bash", str(script)])
    time.sleep(0.2)
    yield proc
    proc.kill()
    proc.wait()


class TestLauncherStaleLock:
    def test_lock_held_by_an_unrelated_live_process_does_not_block_every_pass(
        self, scheduled: Pass, stranger: subprocess.Popen
    ) -> None:
        """A lock left by a crashed pass, from a launcher too old to record a start time,
        names a pid that macOS later gave to some other process. kill -0 succeeds, so on
        trunk every pass is skipped until someone removes the lock."""
        hold_lock(scheduled, stranger, job="photocopier", started=None, hours_old=48)
        scheduled.run()
        log = scheduled.run_log()
        assert "== ingest" in log, f"the pass was skipped behind a stranger's pid:\n{log}"
        assert f"took over a stale lock (pid {stranger.pid}" in log

    def test_reused_pid_is_found_by_its_start_time(
        self, scheduled: Pass, stranger: subprocess.Popen
    ) -> None:
        hold_lock(scheduled, stranger, job="photocopier", started="Thu Jan  1 00:00:00 2026")
        scheduled.run()
        assert "== ingest" in scheduled.run_log()

    def test_lock_of_a_running_pass_is_honored(
        self, scheduled: Pass, live_pass: subprocess.Popen
    ) -> None:
        hold_lock(scheduled, live_pass, job="photocopier", started=start_time(live_pass.pid))
        scheduled.run()
        log = scheduled.run_log()
        assert "skipped: another NAS job (photocopier" in log, log
        assert "== ingest" not in log
        assert (scheduled.lock / "pid").read_text().strip() == str(live_pass.pid)

    def test_pass_writes_its_start_time_into_the_lock(self, scheduled: Pass) -> None:
        fake = scheduled.bin.read_text(encoding="utf-8")
        copy = scheduled.root / "lock-copy"
        scheduled.bin.write_text(
            fake.replace("exec ", f'cp -R {shlex.quote(str(scheduled.lock))} '
                         f'{shlex.quote(str(copy))} 2>/dev/null; exec ', 1),
            encoding="utf-8",
        )
        scheduled.run()
        assert (copy / "started").read_text().strip(), "the lock has no start time"
        assert not scheduled.lock.exists(), "the lock outlived the pass"

    def test_another_jobs_young_lock_is_honored_quietly(
        self, scheduled: Pass, stranger: subprocess.Popen
    ) -> None:
        hold_lock(scheduled, stranger, job="nas-backup", started=None, hours_old=2)
        scheduled.run()
        assert "skipped: another NAS job (nas-backup" in scheduled.run_log()
        assert scheduled.subjects() == []

    def test_lock_held_for_more_than_a_day_is_emailed_once_a_day(
        self, scheduled: Pass, stranger: subprocess.Popen
    ) -> None:
        hold_lock(scheduled, stranger, job="nas-backup", started=None, hours_old=30)
        for _ in range(3):
            scheduled.run()
        blocked = [s for s in scheduled.subjects() if s.startswith("photocopier blocked")]
        assert len(blocked) == 1, scheduled.bodies()
        body = scheduled.bodies()
        assert f"held by nas-backup (pid {stranger.pid})" in body
        assert "last 30 hours" in body
        assert "== ingest" not in scheduled.run_log()

    def test_blocked_email_is_not_sent_on_a_dry_run(
        self, scheduled: Pass, stranger: subprocess.Popen
    ) -> None:
        hold_lock(scheduled, stranger, job="nas-backup", started=None, hours_old=30)
        scheduled.run({"PHOTOCOPIER_DRY_RUN": "1"})
        assert scheduled.subjects() == []
        assert not (scheduled.state / "blocked-date").exists()


def fake_bin(p: Pass, body: str) -> None:
    """Replace the photocopier executable with a shell script, for steps that hang."""
    p.bin.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    p.bin.chmod(0o755)


def short_ingest_limit(tmp_path: Path, seconds: int = 2) -> Path:
    """The launcher with its six-hour ingest limit cut to a few seconds."""
    text = LAUNCHER.read_text(encoding="utf-8")
    assert "step ingest  21600" in text, "setup: the ingest step line moved"
    short = tmp_path / "photocopier-run-short.sh"
    short.write_text(text.replace("step ingest  21600", f"step ingest  {seconds}"),
                     encoding="utf-8")
    return short


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class TestLauncherTimeouts:
    def test_timed_out_step_leaves_no_child_running(
        self, scheduled: Pass, tmp_path: Path
    ) -> None:
        """The alarm used to kill photocopier but not rclone under it, so a timed-out ingest
        kept copying after the pass released the NAS lock."""
        child_pid = tmp_path / "child.pid"
        # rclone's pipes go to photocopier, not the launcher, so the child holds none of the
        # launcher's output open.
        fake_bin(
            scheduled,
            f'if [ "$1" = ingest ]; then sleep 60 >/dev/null 2>&1 & echo $! > {child_pid}; '
            "wait; fi\nexit 0\n",
        )
        subprocess.run(["bash", str(short_ingest_limit(tmp_path))], env=scheduled.env(),
                       capture_output=True, text=True, timeout=120)
        pid = int(child_pid.read_text())
        still_running = alive(pid)
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        assert "ingest timed out after 2s" in scheduled.bodies(), scheduled.bodies()
        assert not scheduled.lock.exists(), "setup: lock still held"
        assert not still_running, "ingest's child outlived the pass that released the lock"

    def test_step_that_ignores_term_is_killed_after_the_grace_period(
        self, scheduled: Pass, tmp_path: Path
    ) -> None:
        fake_bin(scheduled, 'if [ "$1" = ingest ]; then trap "" TERM; sleep 60; fi\nexit 0\n')
        start = time.monotonic()
        subprocess.run(["bash", str(short_ingest_limit(tmp_path))],
                       env=scheduled.env({"STEP_KILL_GRACE": "2"}),
                       capture_output=True, text=True, timeout=120)
        assert time.monotonic() - start < 30, "the step outlived its limit and grace period"
        assert "ingest timed out after 2s" in scheduled.bodies()

    def test_status_call_is_time_limited(self, scheduled: Pass) -> None:
        """`photocopier status` ran with no limit, so a hung status held the lock forever."""
        fake_bin(scheduled, 'if [ "$1" = status ]; then sleep 600; fi\nexit 0\n')
        proc = subprocess.Popen(["bash", str(LAUNCHER)],
                                env=scheduled.env({"STATUS_TIMEOUT": "2",
                                                   "STEP_KILL_GRACE": "1"}),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            pytest.fail("the pass was still in `status` after 30 s")
        assert "status timed out after 2s" in scheduled.bodies(), scheduled.bodies()
        assert not scheduled.lock.exists()

    def test_step_exit_codes_pass_through_the_limit(self, scheduled: Pass) -> None:
        fake_bin(scheduled, 'if [ "$1" = process ]; then echo boom; exit 3; fi\nexit 0\n')
        scheduled.run()
        assert "process exited 3: boom" in scheduled.bodies(), scheduled.bodies()

    def test_every_step_holds_the_mac_awake_through_a_dark_wake(
        self, scheduled: Pass, tmp_path: Path
    ) -> None:
        """caffeinate -i alone let the Mac sleep a second into a pass launchd started in a
        dark wake; two NAS copies then failed with EINVAL. -s is what holds a dark wake."""
        calls = tmp_path / "caffeinate.log"
        shim = scheduled.shims / "caffeinate"
        shim.write_text(
            "#!/bin/sh\n"
            f'flags=""; while [ "${{1#-}}" != "$1" ]; do flags="$flags $1"; shift; done\n'
            # After the flags: perl -e <script> <secs> <grace> <bin> <step> ...
            f'echo "$flags :: $7" >> {shlex.quote(str(calls))}\n'
            'exec "$@"\n',
            encoding="utf-8",
        )
        scheduled.run()
        lines = calls.read_text(encoding="utf-8").splitlines()
        steps = [line.split(" :: ", 1)[1] for line in lines]
        # No SMB share is mounted here, so the launcher skips flush; flush runs through the
        # same step() call.
        assert steps == ["ingest", "process"], lines
        for line in lines:
            assert set(line.split(" :: ")[0].split()) >= {"-i", "-s"}, line

    def test_malformed_limit_falls_back_to_the_default(self, scheduled: Pass) -> None:
        scheduled.run({"STATUS_TIMEOUT": "abc"})
        log = scheduled.run_log()
        assert 'STATUS_TIMEOUT="abc" is not a whole number of seconds' in log
        assert "status timed out" not in scheduled.bodies()


class TestSleepDuringAPass:
    """The Mac slept through the 23:00 pass of 2026-11-23: it started in a dark wake on
    battery, froze for eight hours holding the NAS lock, and resumed with no network. rclone
    failed with "no such host" and a failure email went out for a pass that did nothing wrong.
    """

    def test_a_dark_wake_on_battery_skips_the_pass(self, scheduled: Pass) -> None:
        scheduled.set_power(battery=True, dark_wake=True)
        proc = scheduled.run()
        assert proc.returncode == 0
        log = scheduled.run_log()
        assert "skipped: dark wake on battery power" in log
        assert "== ingest" not in log
        assert not scheduled.lock.exists()
        assert not (scheduled.spool / "ledger.db").exists()
        assert scheduled.subjects() == []
        assert not (scheduled.state / "summary-date").exists()

    def test_a_full_wake_on_battery_runs(self, scheduled: Pass) -> None:
        scheduled.set_power(battery=True, dark_wake=False)
        scheduled.run()
        assert "== ingest" in scheduled.run_log()

    def test_a_dark_wake_on_ac_power_runs(self, scheduled: Pass) -> None:
        """caffeinate -s holds a dark wake on AC power, so there is nothing to skip."""
        scheduled.set_power(battery=False, dark_wake=True)
        scheduled.run()
        assert "== ingest" in scheduled.run_log()

    def test_the_skip_can_be_turned_off(self, scheduled: Pass) -> None:
        scheduled.set_power(battery=True, dark_wake=True)
        scheduled.run({"SKIP_DARK_WAKE_ON_BATTERY": "0"})
        assert "== ingest" in scheduled.run_log()

    @pytest.mark.parametrize("missing", ["power_file", "caps_file"])
    def test_a_mac_that_cannot_answer_runs_the_pass(self, scheduled: Pass, missing: str) -> None:
        """Every signal fails open: a pass that cannot tell is run, as before."""
        scheduled.set_power(battery=True, dark_wake=True)
        getattr(scheduled, missing).unlink()
        scheduled.run()
        assert "== ingest" in scheduled.run_log()

    def test_a_step_cut_off_by_sleep_is_not_a_failure(self, scheduled: Pass) -> None:
        scheduled.wake_ticks.touch()
        scheduled.set_summary_date(date.today())
        proc = scheduled.run(FAIL_VIDEO_COPY)
        assert proc.returncode == 0
        log = scheduled.run_log()
        assert "the Mac slept during ingest, so its result is not counted" in log
        assert "pass stopped early" in log
        assert "== process" not in log
        assert "== flush" not in log
        assert "done with" not in log
        assert scheduled.subjects() == []
        assert not (scheduled.state / "last-failure").exists()
        assert not scheduled.lock.exists()

    def test_the_next_pass_after_a_sleep_delivers_everything(self, scheduled: Pass) -> None:
        scheduled.wake_ticks.touch()
        scheduled.run()
        scheduled.wake_ticks.unlink()
        scheduled.run()
        assert "== process" in scheduled.run_log()
        assert "done" in scheduled.run_log()

    def test_the_daily_summary_says_the_pass_was_cut_short(self, scheduled: Pass) -> None:
        scheduled.wake_ticks.touch()
        body = scheduled.next_day_summary()
        assert "the Mac slept during ingest" in body, body
        assert "daily summary" in "\n".join(scheduled.subjects())

    def test_a_failure_with_no_sleep_is_still_a_failure(self, scheduled: Pass) -> None:
        scheduled.set_summary_date(date.today())
        scheduled.run(FAIL_VIDEO_COPY)
        assert len(failure_subjects(scheduled)) == 1, scheduled.bodies()


def failure_subjects(p: Pass) -> list[str]:
    return [s for s in p.subjects() if s.startswith("photocopier failed")]


def fail_listing(*paths: str) -> dict[str, str]:
    return {"FAKE_RCLONE_FAIL_LSJSON": ",".join(paths)}


class TestLauncherFailureDedupe:
    def test_same_failure_is_emailed_once_in_24_hours(self, scheduled: Pass) -> None:
        """The key hashed the step's last two output lines, which carry the run's ingest
        totals and spool usage, so the same failure looked new on every pass."""
        scheduled.set_summary_date(date.today())
        for _ in range(3):
            scheduled.run(FAIL_VIDEO_COPY)
        assert len(failure_subjects(scheduled)) == 1, scheduled.bodies()

    def test_failure_already_in_todays_summary_is_not_emailed_again(
        self, scheduled: Pass
    ) -> None:
        """The day's first pass sent the summary with FAILURES in it but never wrote
        last-failure, so the second pass emailed the same failure again."""
        scheduled.set_summary_date(date.today() - timedelta(days=1))
        scheduled.run(FAIL_VIDEO_COPY)
        assert any("needs attention" in s for s in scheduled.subjects()), "setup"
        scheduled.run(FAIL_VIDEO_COPY)
        assert failure_subjects(scheduled) == [], scheduled.bodies()

    def test_a_different_failure_is_emailed(self, scheduled: Pass) -> None:
        scheduled.set_summary_date(date.today())
        scheduled.run(fail_listing(CAMERA_ROLL))
        scheduled.run(fail_listing(CAMERA_ROLL, PHONE_2))
        scheduled.run(fail_listing(PHONE_2))
        assert len(failure_subjects(scheduled)) == 3, scheduled.bodies()

    def test_same_failure_a_day_later_is_emailed_again(self, scheduled: Pass) -> None:
        scheduled.set_summary_date(date.today())
        scheduled.run(FAIL_VIDEO_COPY)
        key = (scheduled.state / "last-failure").read_text().split()[0]
        stale = int(time.time()) - 25 * 3600
        (scheduled.state / "last-failure").write_text(f"{key} {stale}\n")
        scheduled.run(FAIL_VIDEO_COPY)
        assert len(failure_subjects(scheduled)) == 2

    def test_summary_without_failures_leaves_no_failure_key(self, scheduled: Pass) -> None:
        scheduled.set_summary_date(date.today() - timedelta(days=1))
        scheduled.run()
        assert not (scheduled.state / "last-failure").exists()


def mounted_share_was_attempted(p: Pass) -> bool:
    return p.mount_log.exists()


class TestLauncherAwayFromHome:
    def test_away_summary_is_quiet_about_an_old_backlog(self, scheduled: Pass) -> None:
        """Files waiting for the NAS are not a problem while the Mac is away from it."""
        scheduled.set_network(router=AWAY_ROUTER)
        scheduled.run(NAS_ENV)
        backdate_backlog(scheduled.spool / "ledger.db", days=5)
        email = scheduled.next_day_summary(NAS_ENV)
        assert scheduled.subjects()[-1].endswith("OK, away from home"), email
        assert (
            f"Away from home since {date.today():%Y-%m-%d} (on another network, "
            f"router {AWAY_ROUTER}), so delivery waits until you are back."
        ) in email, email
        assert "WARNING: undelivered" not in email, email
        log = scheduled.run_log()
        assert "== ingest" in log and "== process" in log, log

    def test_at_home_an_old_backlog_still_needs_attention(self, scheduled: Pass) -> None:
        scheduled.set_network(router=HOME_ROUTER_ADDR, mac=HOME_MAC)
        scheduled.run(NAS_ENV)
        backdate_backlog(scheduled.spool / "ledger.db", days=5)
        email = scheduled.next_day_summary(NAS_ENV)
        assert scheduled.subjects()[-1].endswith("needs attention"), email
        assert_once_above_status(email, "WARNING: undelivered files have been waiting 5 days.")

    def test_without_home_router_an_old_backlog_is_reported_as_before(
        self, scheduled: Pass
    ) -> None:
        scheduled.set_network(router=AWAY_ROUTER)
        scheduled.run(NAS_ONLY)
        backdate_backlog(scheduled.spool / "ledger.db", days=5)
        email = scheduled.next_day_summary(NAS_ONLY)
        assert scheduled.subjects()[-1].endswith("needs attention"), email
        assert_once_above_status(email, "WARNING: undelivered files have been waiting 5 days.")
        assert mounted_share_was_attempted(scheduled), "without HOME_ROUTER the mount is tried"

    def test_away_from_home_the_mount_is_not_attempted(self, scheduled: Pass) -> None:
        scheduled.set_network(router=AWAY_ROUTER)
        scheduled.run(NAS_ENV)
        assert not mounted_share_was_attempted(scheduled), scheduled.mount_log.exists()
        assert (
            f"away from home: on another network, router {AWAY_ROUTER}; "
            "not trying to mount the NAS"
        ) in scheduled.run_log()

    def test_at_home_the_missing_share_is_mounted(self, scheduled: Pass) -> None:
        scheduled.mount_ok.touch()
        scheduled.set_network(router=HOME_ROUTER_ADDR, mac=HOME_MAC)
        scheduled.run(NAS_ENV)
        assert mounted_share_was_attempted(scheduled), scheduled.run_log()
        assert "NAS mounted at" in scheduled.run_log()

    def test_a_lookalike_router_is_tried_and_a_failed_mount_is_quiet(
        self, scheduled: Pass
    ) -> None:
        scheduled.state.mkdir(parents=True)
        (scheduled.state / "home-router-mac").write_text(f"{HOME_MAC}\n", encoding="utf-8")
        scheduled.set_network(router=HOME_ROUTER_ADDR, mac=OTHER_MAC)
        scheduled.run(NAS_ENV)
        backdate_backlog(scheduled.spool / "ledger.db", days=5)
        email = scheduled.next_day_summary(NAS_ENV)
        assert mounted_share_was_attempted(scheduled), scheduled.run_log()
        assert scheduled.subjects()[-1].endswith("OK, away from home"), email
        assert "Away from home since" in email and "not the home router" in email, email
        assert (scheduled.state / "home-router-mac").read_text().strip() == HOME_MAC

    def test_a_real_failure_while_away_still_needs_attention(self, scheduled: Pass) -> None:
        fake_bin(scheduled, 'if [ "$1" = ingest ]; then echo boom; exit 3; fi\nexit 0\n')
        scheduled.set_network(router=AWAY_ROUTER)
        email = scheduled.next_day_summary(NAS_ENV)
        assert scheduled.subjects()[-1].endswith("needs attention"), email
        assert "ingest exited 3: boom" in email, email
        assert "Away from home since" in email, email

    def test_a_share_mounted_over_a_vpn_runs_as_before(self, scheduled: Pass) -> None:
        scheduled.mounted.touch()
        scheduled.set_network(router=AWAY_ROUTER)
        email = scheduled.next_day_summary(NAS_ENV)
        assert not mounted_share_was_attempted(scheduled), email
        assert "== flush" in scheduled.run_log(), scheduled.run_log()
        assert "Away from home since" not in email, email
        assert not scheduled.subjects()[-1].endswith("OK, away from home"), email


class TestHomeRouterLearning:
    def test_a_share_mounted_at_home_teaches_the_router_mac(self, scheduled: Pass) -> None:
        scheduled.mount_ok.touch()
        scheduled.set_network(router=HOME_ROUTER_ADDR, mac=HOME_MAC)
        scheduled.run(NAS_ENV)
        assert (scheduled.state / "home-router-mac").read_text().strip() == HOME_MAC
        assert f"learned the home router's MAC: {HOME_MAC}" in scheduled.run_log()

    def test_a_mount_that_fails_teaches_nothing(self, scheduled: Pass) -> None:
        scheduled.set_network(router=HOME_ROUTER_ADDR, mac=HOME_MAC)
        scheduled.run(NAS_ENV)
        assert not (scheduled.state / "home-router-mac").exists()

    def test_away_from_home_teaches_nothing(self, scheduled: Pass) -> None:
        scheduled.mount_ok.touch()
        scheduled.set_network(router=AWAY_ROUTER, mac=OTHER_MAC)
        scheduled.run(NAS_ENV)
        assert not (scheduled.state / "home-router-mac").exists()

    def test_a_changed_router_mac_is_relearned_after_a_successful_mount(
        self, scheduled: Pass
    ) -> None:
        scheduled.state.mkdir(parents=True)
        (scheduled.state / "home-router-mac").write_text(f"{OTHER_MAC}\n", encoding="utf-8")
        scheduled.mount_ok.touch()
        scheduled.set_network(router=HOME_ROUTER_ADDR, mac=HOME_MAC)
        scheduled.run(NAS_ENV)
        assert (scheduled.state / "home-router-mac").read_text().strip() == HOME_MAC
        assert f"changed from {OTHER_MAC} to {HOME_MAC}" in scheduled.run_log()


class TestAwaySince:
    def test_first_away_pass_records_the_date_and_the_next_keeps_it(
        self, scheduled: Pass
    ) -> None:
        scheduled.set_network(router=AWAY_ROUTER)
        scheduled.run(NAS_ENV)
        since = scheduled.state / "away-since"
        assert since.read_text().strip() == date.today().isoformat()
        since.write_text("2026-11-20\n", encoding="utf-8")
        email = scheduled.next_day_summary(NAS_ENV)
        assert since.read_text().strip() == "2026-11-20", "the next away pass moved the date"
        assert "Away from home since 2026-11-20" in email, email

    def test_being_home_clears_the_away_date(self, scheduled: Pass) -> None:
        scheduled.state.mkdir(parents=True)
        (scheduled.state / "away-since").write_text("2026-11-20\n", encoding="utf-8")
        scheduled.set_network(router=HOME_ROUTER_ADDR, mac=HOME_MAC)
        scheduled.run(NAS_ENV)
        assert not (scheduled.state / "away-since").exists()


class TestUnreadableNetwork:
    def test_ifconfig_that_fails_counts_as_unknown(self, scheduled: Pass) -> None:
        scheduled.set_network(router=AWAY_ROUTER)
        (scheduled.net / "ifaces").unlink()
        scheduled.run(NAS_ENV)
        log = scheduled.run_log()
        assert mounted_share_was_attempted(scheduled), log
        assert "away from home" not in log, log

    def test_ipconfig_not_found_counts_as_unknown(self, scheduled: Pass) -> None:
        scheduled.set_network(router=AWAY_ROUTER)
        scheduled.ipconfig_absent.touch()
        scheduled.run(NAS_ENV)
        log = scheduled.run_log()
        assert mounted_share_was_attempted(scheduled), log
        assert "away from home" not in log, log
