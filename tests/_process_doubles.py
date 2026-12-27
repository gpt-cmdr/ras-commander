"""Stand-ins for the psutil calls that list processes."""


def install_processes(monkeypatch, psutil_module, processes):
    """Make *psutil_module* report only these processes.

    *processes* is a sequence of stand-ins, or a function that returns one.
    """
    current = processes if callable(processes) else lambda: processes

    def process(pid):
        for candidate in current():
            if candidate.pid == pid:
                return candidate
        raise psutil_module.NoSuchProcess(pid)

    monkeypatch.setattr(psutil_module, "pids", lambda: [p.pid for p in current()])
    monkeypatch.setattr(psutil_module, "Process", process)
