#!/usr/bin/env python3
"""PreToolUse guard (Bash|Edit|Write|NotebookEdit) for factory roles.

Acts only when agent_type starts with agent-factory:, so the main session is never
touched. Exit 2 with a one-line reason on stderr blocks the call. Any other
failure lets the call through: the guard must not break a session.

Every factory role:
- may not merge a pull request (gh pr merge, gh api merge calls),
- may not force-push,
- may not run the CLI with --by-user, lesson accept, lesson forget or project remove,
- may not record a risk review audit result (review audit --pr) or file a relaxation (review relax):
  calibration evidence and relaxations come from the main session on the user's ask,
- may not change a project's version control learning settings (vcs.level, vcs.third_party),
  through the CLI or by editing project.json: opting in is the user's decision,
- may not edit, write, remove or move lesson files (the brain changes them through the CLI),
- may not edit, write, remove or move review policy files (a repo's .agents/review-policy.json, the
  plugin's policy/review-policy*.json): only the user changes policy. Bash checks cover redirects,
  rm/mv/cp-style verbs, sed -i and git rm/mv/checkout/restore, not every way a program can write a
  file; the backstop is that review floors read the policy from the PR's base side and a change to
  a policy file is itself in the high-floor review-policy category,
- must end any GitHub comment, review or reply it posts with the marker line.
Only lead-eng opens pull requests. lead-eng and worker-implementer may git push; the implementer only
`git push -u origin <its work branch>`, never a shared branch such as main.

Merging (phase 4 of risk review, docs/risk-review.md): lead-eng alone may merge, and only with one plain
`gh pr merge <full PR URL> --match-head-commit <sha> [--merge|--squash|--rebase] [--delete-branch]`
backed by a fresh merge ticket from `agent-factory review gate` for that PR, head and base. This check fails
closed: anything it can't parse or read blocks the merge. No role may write the merge-ticket folder or
set a project's auto_merge.
"""
import sys

sys.dont_write_bytecode = True  # keep the plugin folder free of __pycache__

import os
import re
import sys

from _common import factory_role, read_input

MARKER = "<!-- agent-factory -->"
PUSH_ROLES = {"lead-eng"}
# Workers that commit may push their own branch (the user's rule, 2026-12-05), never open or merge a PR.
WORKER_PUSH_ROLES = {"worker-implementer"}
PROTECTED_BRANCHES = {"main", "master", "develop", "trunk", "production", "prod", "release", "staging", "head"}


def worker_push_problem(rest):
    """None when a worker's push names one remote and one work branch; else why it is blocked."""
    words = [w for w in tokens(rest) if w not in ("-u", "--set-upstream")]
    if any(w.startswith("-") for w in words):
        return "push with plain `git push -u origin <your branch>`, no other flags"
    if len(words) != 2:
        return "name the remote and your branch: git push -u origin <your branch>"
    ref = words[1]
    if re.search(r"[$`*?\[\]{}~:]", ref):
        return "name your branch plainly, with no refspec, variables or patterns"
    if ref.split("/")[-1].lower() in PROTECTED_BRANCHES or ref.lower() in PROTECTED_BRANCHES:
        return f"workers never push to {ref}; push your own work branch"
    return None

SEP = re.compile(r"&&|\|\||[;|&\n()`]|\$\(")
WRITE_FLAGS = re.compile(
    r"(\s-[fF]|--field\b|--raw-field\b|--input\b|-X\s*['\"]?(POST|PATCH|PUT|DELETE)\b|--method[=\s]+['\"]?(POST|PATCH|PUT|DELETE)\b)",
    re.IGNORECASE,
)


def block(reason):
    sys.stderr.write("Blocked by agent-factory: " + reason + "\n")
    sys.exit(2)


# ---------- data dir and lesson paths ----------

def data_dir():
    try:
        from agent_factory import api

        return str(api.data_dir())
    except Exception:
        pass
    # Same order as the contract, for when the library can't load.
    for var in ("AGENT_FACTORY_DATA", "CLAUDE_PLUGIN_OPTION_DATA_DIR"):
        if os.environ.get(var, "").strip():
            return os.path.expanduser(os.environ[var].strip())
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    try:
        with open(os.path.join(base, "agent-factory", "data_dir"), encoding="utf-8") as handle:
            value = handle.read().strip()
            if value:
                return os.path.expanduser(value)
    except OSError:
        pass
    return os.path.expanduser("~/.agent-factory")


class Lessons:
    """Knows whether a path is a lesson file, a lessons dir, or a dir above one."""

    def __init__(self, root):
        self.roots = {os.path.normpath(root), os.path.realpath(root)}
        self.raw = os.path.normpath(root)

    def expand(self, path, cwd):
        for var in ("${AGENT_FACTORY_DATA}", "$AGENT_FACTORY_DATA"):
            path = path.replace(var, self.raw)
        home = os.path.expanduser("~")
        for var in ("${HOME}", "$HOME"):
            path = path.replace(var, home)
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            path = os.path.join(cwd or os.getcwd(), path)
        return os.path.normpath(path)

    def is_data_path(self, path, cwd):
        """True for a path inside the data folder."""
        full = self.expand(path, cwd)
        cands = {full}
        try:
            cands.add(os.path.realpath(full))
        except Exception:
            pass
        return any(c == r or c.startswith(r + os.sep) for c in cands for r in self.roots)

    def tickets(self, path, cwd):
        """True for what the merge gate trusts: merge tickets and the factory's PR list (state),
        stored classifications (reviews), a project's project.json (auto_merge), or a folder above them
        inside the data folder. Only the CLI writes these."""
        if not path:
            return False
        full = self.expand(path, cwd)
        cands = {full}
        try:
            cands.add(os.path.realpath(full))
        except Exception:
            pass
        for cand in cands:
            for root in self.roots:
                for t in (os.path.join(root, "state", "merge-tickets"), os.path.join(root, "reviews")):
                    if cand == t or cand.startswith(t + os.sep):
                        return True
                if cand in (root, os.path.join(root, "state"), os.path.join(root, "projects"),
                            os.path.join(root, "state", "prs.json")):
                    return True
                proj = os.path.join(root, "projects") + os.sep
                if cand.startswith(proj) and os.path.basename(cand) == "project.json":
                    return True
        return False

    def pointer(self, path, cwd):
        """True for the data-folder pointer file or its folder: rewriting it moves the data folder the CLI
        and this guard read, and with it every protection keyed to that folder."""
        if not path:
            return False
        dirs = {os.path.join(os.path.expanduser("~"), ".config", "agent-factory")}
        try:
            from agent_factory import paths as _paths
            dirs.add(str(_paths.pointer_file().parent))
        except Exception:
            pass
        full = self.expand(path, cwd)
        cands = {full}
        try:
            cands.add(os.path.realpath(full))
        except Exception:
            pass
        return any(c == d or c.startswith(d + os.sep) for c in cands for d in dirs)

    def protected(self, path, cwd):
        """True for a path inside a lessons dir, or D, D/user, D/projects, D/projects/<k> (removing those removes lessons)."""
        if not path:
            return False
        full = self.expand(path, cwd)
        candidates = {full}
        try:
            candidates.add(os.path.realpath(full))
        except Exception:
            pass
        for cand in candidates:
            for root in self.roots:
                if cand != root and not cand.startswith(root + os.sep):
                    continue
                parts = [] if cand == root else os.path.relpath(cand, root).split(os.sep)
                if not parts:
                    return True
                if parts[0] == "user" and (len(parts) == 1 or parts[1] == "lessons"):
                    return True
                if parts[0] == "projects" and (len(parts) <= 2 or parts[2] == "lessons"):
                    return True
        return False


# ---------- review policy paths ----------

POLICY_GLOB = re.compile(r"^review-policy[^/]*\.json$", re.IGNORECASE)


def _abs(path, cwd):
    home = os.path.expanduser("~")
    for var in ("${HOME}", "$HOME"):
        path = path.replace(var, home)
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        path = os.path.join(cwd or os.getcwd(), path)
    return os.path.normpath(path)


def policy_protected(path, cwd):
    """True for .agents/review-policy.json, policy/review-policy*.json, or the .agents or policy folder
    holding one (moving or removing the folder removes the file)."""
    if not path:
        return False
    full = _abs(path, cwd)
    cands = {full}
    try:
        cands.add(os.path.realpath(full))
    except Exception:
        pass
    for cand in cands:
        name, parent = os.path.basename(cand), os.path.basename(os.path.dirname(cand))
        if parent == ".agents" and name == "review-policy.json":
            return True
        if parent == "policy" and POLICY_GLOB.match(name):
            return True
        if name == ".agents" and os.path.exists(os.path.join(cand, "review-policy.json")):
            return True
        if name == "policy":
            try:
                if any(POLICY_GLOB.match(n) for n in os.listdir(cand)):
                    return True
            except OSError:  # not a folder, or unreadable: not a policy folder we can see
                pass
    return False


# ---------- Bash parsing ----------

def segments(command):
    return [s.strip() for s in SEP.split(command) if s and s.strip()]


def tokens(segment):
    return [t.strip("\"'") for t in segment.split() if t.strip("\"'")]


ERASE_VERBS = {"rm", "rmdir", "unlink", "shred", "mv", "touch", "truncate", "ln", "chmod", "tee"}
COPY_VERBS = {"cp", "rsync", "install", "ditto"}


GIT_WRITE_SUBS = {"rm", "mv", "checkout", "restore"}


def bash_writes(command, cwd, protected, expand, git_writes=False):
    """True when the command may write, move or remove a path protected(path, cwd) accepts.

    expand(path, cwd) resolves cd targets. git_writes also checks git rm/mv/checkout/restore paths,
    for protected files that live in a repository."""
    command = command.replace(">|", ">")  # clobber redirect; SEP would split it at the pipe
    cur = cwd
    for seg in segments(command):
        words = tokens(seg)
        if not words:
            continue
        if words[0] == "cd" and len(words) > 1:
            cur = expand(words[1], cur)
            continue
        # Redirection targets: > file, >> file, >file.
        for target in re.findall(r"(?<![0-9&<-])>>?\s*(['\"]?[^\s;|&'\"]+)", seg):
            if protected(target.strip("\"'"), cur):
                return True
        names = {os.path.basename(w) for w in words}
        paths = [w for w in words[1:] if not w.startswith("-")]
        inplace = re.search(r"\b(sed|perl|gsed)\s+(-\w*i|--in-place)", seg) or "-delete" in words
        if names & ERASE_VERBS or inplace or ("find" in names and re.search(r"-exec\s+(rm|mv)\b", seg)):
            if any(protected(p, cur) for p in paths):
                return True
        if names & COPY_VERBS and paths and protected(paths[-1], cur):
            return True
        if git_writes and "git" in names:
            m = re.search(r"\bgit\b(?:\s+-C\s+(\S+))?(?:\s+(?:-c\s+\S+|--[\w-]+(?:=\S+)?))*\s+(\w+)\b(.*)", seg)
            if m and m.group(2) in GIT_WRITE_SUBS:
                where = expand(m.group(1).strip("\"'"), cur) if m.group(1) else cur
                rest = [t for t in tokens(m.group(3)) if not t.startswith("-")]
                if any(protected(t, where) for t in rest):
                    return True
    return False


def bash_touches_lessons(command, cwd, lessons):
    return bash_writes(command, cwd, lessons.protected, lessons.expand)


def bash_touches_policy(command, cwd):
    return bash_writes(command, cwd, policy_protected, _abs, git_writes=True)


# ---------- quoted text in commands that only print, search or record it ----------

# Every segment of a masked command must start with one of these. None of them runs its
# arguments. The git subcommand must come right after git: global options such as
# -c alias.x='!cmd' or -c core.pager=cmd make git run text.
SAFE_HEADS = {"echo", "grep", "egrep", "fgrep", "cd"}
SAFE_GIT = {"log", "commit", "status", "add", "diff"}


class _Raw(Exception):
    """The command uses shell syntax the masker doesn't model; check it as written."""


def mask_quoted_text(command):
    """Blank quoted text when the whole command only prints, searches or records it.

    `echo "gh pr merge"` reads as `echo ""`. The command is returned unchanged unless every
    segment starts with a safe command and nothing can capture or reroute its output (pipes,
    redirects, groups, substitutions, heredocs). Any shell syntax this small lexer could read
    differently from the shell also returns it unchanged, so the checks see it as before.
    """
    try:
        return _mask(command)
    except Exception:
        return command


def _safe_segment(words):
    """words: (text, had_quotes) pairs for one segment."""
    if not words or words[0][1]:
        return False
    head = words[0][0]
    if head in SAFE_HEADS:
        return True
    if head != "git" or len(words) < 2 or words[1][1] or words[1][0] not in SAFE_GIT:
        return False
    if words[1][0] == "commit":
        # --edit hands the message to an editor, which can be set to run it.
        for text, quoted in words[2:]:
            if not quoted and (text.startswith("--e") or re.fullmatch(r"-[a-zA-Z]*e[a-zA-Z]*", text)):
                return False
    return True


def _mask(command):
    if "<<" in command:
        raise _Raw()
    out = []
    words, word = [], {"text": "", "quoted": False}

    def end_word():
        if word["text"]:
            words.append((word["text"], word["quoted"]))
        word["text"], word["quoted"] = "", False

    def end_segment():
        end_word()
        if words and not _safe_segment(words):
            raise _Raw()
        words.clear()

    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if c == "'":
            j = command.find("'", i + 1)
            if j < 0:
                raise _Raw()
            out.append("''")
            word["text"] += command[i:j + 1]
            word["quoted"] = True
            i = j + 1
        elif c == '"':
            j = command.find('"', i + 1)
            if j < 0:
                raise _Raw()
            span = command[i:j + 1]
            # Backslashes, $( and backticks, and ${ (${x@P}) can run or reshape text inside double quotes.
            if "\\" in span or "$(" in span or "`" in span or "${" in span:
                raise _Raw()
            out.append('""')
            word["text"] += span
            word["quoted"] = True
            i = j + 1
        elif c in "\\#()`{}<>" or (c == "$" and command[i + 1:i + 2] in ("'", '"')):
            raise _Raw()
        elif c in ";&|\n":
            j = i
            while j < n and command[j] in ";&|\n":
                j += 1
            sep = command[i:j]
            if "|" in sep.replace("||", ""):
                raise _Raw()
            end_segment()
            out.append(sep)
            i = j
        else:
            if c in " \t":
                end_word()
            else:
                word["text"] += c
            out.append(c)
            i += 1
    end_segment()
    return "".join(out)


def git_push_segments(command):
    pat = re.compile(r"\bgit\b(?:\s+(?:-C\s+\S+|-c\s+\S+|--[\w-]+(?:=\S+)?))*\s+push\b(.*)")
    out = []
    for seg in segments(command):
        match = pat.search(seg)
        if match:
            out.append(match.group(1))
    return out


def is_force_push(rest):
    """Also true for a push that deletes remote branches: --delete, -d, --prune, or a :ref refspec."""
    for word in tokens(rest):
        if word in ("--force", "--force-if-includes", "--mirror", "--delete", "--prune") or word.startswith("--force-with-lease"):
            return True
        if word.startswith(":") and len(word) > 1:
            return True
        if re.fullmatch(r"-[a-zA-Z]*d[a-zA-Z]*", word):
            return True
        if re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", word):
            return True
        if word.startswith("+") and len(word) > 1:
            return True
    return False


def gh_api_segments(command):
    return [s for s in segments(command) if re.search(r"\bgh\s+api\b", s)]


def gh_sub(command, sub):
    return any(re.search(r"\bgh\b.*\bpr\s+" + sub + r"\b", s) for s in segments(command))


def graphql_mutation(command, names):
    return re.search(r"\bgh\s+api\s+graphql\b", command) and re.search(
        r"mutation[\s\S]*\b(" + names + r")\b", command
    )


def is_merge(command):
    if gh_sub(command, "merge"):
        return True
    for seg in gh_api_segments(command):
        if re.search(r"/(pulls/\d+/merge|merges|merge-upstream)\b", seg) and WRITE_FLAGS.search(seg):
            return True
    return bool(graphql_mutation(command, r"mergePullRequest|enablePullRequestAutoMerge|mergeBranch"))


def is_pr_create(command):
    if gh_sub(command, "create"):
        return True
    for seg in gh_api_segments(command):
        if re.search(r"repos/[^/\s]+/[^/\s]+/pulls/?(?=[\s'\"?]|$)", seg) and WRITE_FLAGS.search(seg):
            return True
    return bool(graphql_mutation(command, r"createPullRequest"))


def posts_without_marker(command, cwd):
    """Ported from the legacy require-factory-marker hook."""
    if "gh " not in command:
        return False
    subcommand = re.search(r"\bgh\s+(pr|issue)\s+(comment|review)\b", command)
    rest_write = re.search(r"\bgh\s+api\b[^|;&]*/(comments|reviews|replies)\b", command) and re.search(
        r"(\s-f\s|\s-F\s|--field\b|--raw-field\b|--input\b|-X\s*(POST|PATCH|PUT)\b|--method\s+(POST|PATCH|PUT)\b)",
        command,
    )
    graphql_write = re.search(r"\bgh\s+api\s+graphql\b", command) and re.search(
        r"mutation[\s\S]*\b(add\w*Comment|addPullRequestReview\w*|add\w*Reply|submitPullRequestReview|update\w*Comment)\b",
        command,
    )
    if not (subcommand or rest_write or graphql_write):
        return False
    if MARKER in command:
        return False
    # The body may come from a file: --body-file F, -F body=@F, --input F.
    files = re.findall(r"--body-file[=\s]+(\S+)", command)
    files += re.findall(r"-F\s+\w+=@(\S+)", command)
    files += re.findall(r"--input[=\s]+(\S+)", command)
    for name in files:
        name = name.strip("\"'")
        if name == "-":
            continue
        path = name if os.path.isabs(name) else os.path.join(cwd or os.getcwd(), name)
        try:
            with open(os.path.expanduser(path), encoding="utf-8") as handle:
                if MARKER in handle.read():
                    return False
        except OSError:
            pass
    return True


LEAD_MERGE_FLAGS = {"--merge", "--squash", "--rebase", "--delete-branch", "-m", "-s", "-r", "-d"}
MERGE_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)$")
SHA40 = re.compile(r"^[0-9a-fA-F]{40}$")


def lead_merge_problem(command):
    """None when command is one plain, ticketed `gh pr merge`; else why it is blocked. Fails closed."""
    try:
        text = command.strip()
        if re.search(r"[;&|<>()`$\\'\"\n]", text):
            return ("merge with one plain command and nothing else on the line: gh pr merge <PR URL> "
                    "--match-head-commit <sha> (no quotes, variables, pipes or other commands)")
        words = text.split()
        if words[:3] != ["gh", "pr", "merge"]:
            return "merge only with gh pr merge <PR URL> --match-head-commit <sha>"
        url, sha, rest = None, None, words[3:]
        i = 0
        while i < len(rest):
            w = rest[i]
            if w == "--match-head-commit" and i + 1 < len(rest):
                sha, i = rest[i + 1], i + 2
                continue
            if w.startswith("--match-head-commit="):
                sha, i = w.split("=", 1)[1], i + 1
                continue
            if w in LEAD_MERGE_FLAGS:
                i += 1
                continue
            if w.startswith("-"):
                return f"{w} is not allowed in an agent merge (no --admin, --auto, --repo or other flags)"
            if url is not None:
                return "name exactly one pull request"
            url, i = w, i + 1
        m = MERGE_URL.match(url or "")
        if not m:
            return "name the pull request by its full URL: https://github.com/<owner>/<repo>/pull/<number>"
        if not sha or not SHA40.match(sha):
            return "add --match-head-commit <the 40-character head sha the gate printed>"
        import signal
        from agent_factory import review_gate
        # Bound parsing and matching too. The host would allow the merge if the hook itself timed out.
        signal.signal(signal.SIGALRM, lambda *_: block("merge ticket recheck deadline exceeded"))
        signal.alarm(review_gate.RECHECK_SECONDS)
        try:
            return review_gate.check_ticket(f"{m.group(1)}/{m.group(2)}", int(m.group(3)), sha.lower())
        finally:
            signal.alarm(0)
    except Exception as exc:  # fail closed
        return "could not check the merge ticket (%s); the user merges this one" % (str(exc)[:120],)


# ---------- checks ----------

def check_bash(role, command, cwd, lessons):
    if re.search(r"agent[-_]factory", command, re.IGNORECASE):
        if re.search(r"--by-user\b", command):
            block("--by-user is only for the main session acting on the user's own words.")
        if re.search(r"\blesson\s+(accept|forget)\b", command):
            block("lesson accept and lesson forget are the user's decisions; ask the main session.")
        if re.search(r"\bproject\s+remove\b", command):
            block("removing a project is the user's decision; ask the main session.")
        # Printed or searched text is blanked first (grep "review relax" is fine); quotes are then dropped,
        # so review "relax" still reads as the command.
        ran = re.sub(r"[\"'\\]", "", mask_quoted_text(command))
        if re.search(r"\breview\s+relax\b", ran) or re.search(r"\breview\s+audit\b[^|;&\n]*--pr\b", ran):
            block("audit results and relaxations are recorded by the main session; return your packet instead.")
        bare = re.sub(r"[\"'\\]", "", command)
        if re.search(r"\bproject\s+(set\s+(vcs\.|level\s*=|third_party\s*=)|init\b.*--vcs-)", bare):
            block("turning version control learning on or off is the user's decision; ask the main session.")
        if re.search(r"\bproject\s+set\s+auto_merge\b", bare):
            block("which risk tiers agents may merge is the user's decision; ask the main session.")
        # Settings and the merge gate must be literal commands: a variable, substitution or eval could
        # spell auto_merge, and an environment override (PATH=, AGENT_FACTORY_DATA=, GH_*) could feed the
        # gate a fake gh or another data folder and so forge a ticket.
        # Roles only read projects (project show or list). Any other project command, or a subcommand
        # spelled with a variable, substitution or pattern, is blocked: settings such as auto_merge are
        # the user's, and a denylist of spellings can always be dodged.
        for m in re.finditer(r"agent[-_]factory\S*\s+(\S+)(?:\s+(\S+))?", bare):
            first, second = m.group(1), m.group(2) or ""
            if re.search(r"[$`*?\[\]{}~]", first) or (first == "project" and re.search(r"[$`*?\[\]{}~]", second)):
                block("run agent-factory commands as plain words, no variables, substitutions or patterns.")
            if first == "project" and second not in ("show", "list", "--help", "-h"):
                block("project settings are the user's; roles only run project show or list. Ask the main session.")
        unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", "", command)  # PR text may mention VAR= or env
        if re.search(r"\breview\s+gate\b", bare) and (
                re.search(r"[$`]|\beval\b", command) or re.search(r"\benv\b", unquoted)
                or re.search(r"(^|[\s;&|(])[A-Za-z_][A-Za-z0-9_]*=", unquoted)):
            block("run the merge gate as a plain command: agent-factory review gate <PR URL>, "
                  "no environment overrides, variables or substitutions.")
    if bash_touches_lessons(command, cwd, lessons):
        block(lesson_reason(role))
    # A path naming the ticket folder is blocked in any command, so a script can't write it either;
    # the bare word (a grep, a commit message) is fine.
    if bash_writes(command, cwd, lessons.tickets, lessons.expand) or re.search(r"/merge-tickets(?![\w-])", command):
        block(TICKET_REASON)
    if bash_writes(command, cwd, lessons.pointer, lessons.expand) or re.search(r"agent-factory/data_dir\b", command):
        block(POINTER_REASON)
    # Merge, push and PR checks skip quoted text that only gets printed, searched or recorded.
    # The lesson, CLI and marker checks above and below need the quoted paths and bodies.
    runnable = mask_quoted_text(command)
    if is_merge(runnable):
        if role != "lead-eng":
            block("only lead-eng merges, and only through the review gate; report back instead.")
        problem = lead_merge_problem(command)
        if problem:
            block(problem)
    pushes = git_push_segments(runnable)
    if any(is_force_push(rest) for rest in pushes):
        block("force-pushing and deleting remote branches are not allowed for factory roles.")
    if role not in PUSH_ROLES:
        if pushes and role not in WORKER_PUSH_ROLES:
            block("only lead-eng and the implementer push; report your commits in your receipt instead.")
        for rest in pushes:
            problem = worker_push_problem(rest)
            if problem:
                block(problem)
        if is_pr_create(runnable):
            block("only lead-eng opens pull requests; report back instead.")
    if posts_without_marker(command, cwd):
        block(
            "this posts to GitHub as the user without the marker line %s. Add it as the last line "
            "of the comment so the factory knows the comment is its own, then run the command again." % MARKER
        )
    # Last, so an error in the newer path checks can't skip the checks above (errors let the call through).
    if bash_touches_policy(command, cwd):
        block(POLICY_REASON)


TICKET_REASON = ("merge tickets, stored classifications, the PR list and project settings are written only "
                 "by the agent-factory CLI; run its commands instead.")
POINTER_REASON = "the data-folder pointer is set by the factory's SessionStart hook from the user's settings; leave it alone."
POLICY_REASON = "review policy files are the user's to change; describe the change you want and ask the main session."


def lesson_reason(role):
    if role == "brain":
        return "change lessons through the agent-factory lesson commands, not by editing or moving files."
    return "lesson files belong to the brain and the user; only the agent-factory CLI changes them."


def main():
    data = read_input()
    role = factory_role(data)
    if not role:
        return
    tool = data.get("tool_name") or ""
    tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    cwd = data.get("cwd") or os.getcwd()
    lessons = Lessons(data_dir())
    if tool in ("Bash", "Monitor"):
        command = tool_input.get("command")
        if isinstance(command, str) and command.strip():
            if tool == "Monitor" and is_merge(mask_quoted_text(command)):
                block("merge with a Bash call, after the review gate; never from Monitor.")
            check_bash(role, command, cwd, lessons)
    elif tool in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if isinstance(path, str) and lessons.protected(path, cwd):
            block(lesson_reason(role))
        if isinstance(path, str) and lessons.tickets(path, cwd):
            block(TICKET_REASON)
        if isinstance(path, str) and lessons.pointer(path, cwd):
            block(POINTER_REASON)
        if isinstance(path, str) and policy_protected(path, cwd):
            block(POLICY_REASON)
        if isinstance(path, str) and os.path.basename(path) == "project.json" and lessons.is_data_path(path, cwd):
            block("project settings, such as version control learning, are the user's decision; ask the main session.")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException as exc:  # a broken guard must not break the session
        try:
            sys.stderr.write("agent-factory guard error: %s\n" % (exc,))
        except Exception:
            pass
    sys.exit(0)
