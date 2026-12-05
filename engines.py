"""One analysis engine on one log -- the unit of work app/jobs.py hands to a
worker process. Deliberately free of Flask/database imports so a worker
process starts quickly; the engines themselves are untouched."""


def run(name, path, drone_model=None):
    if name == "analyzer":
        from analyzer import process_log
        return process_log(path, drone_model=drone_model)
    if name == "investigator":
        from investigator import investigate
        return investigate(path)
    if name == "multilog":
        from multilog_analyzer import analyze_single_log
        return analyze_single_log(path)
    if name == "advanced":
        from advanced import analyse
        return analyse(path)
    raise ValueError(f"unknown engine {name!r}")
