"""Risk levels as auditable data. Rules raise a level and never lower one.

The path rules below are the defaults. A project extends or exempts them in
`runs/_risk.json` (see risk_rules.py), the file a gate answer's rule change writes, so a
ruling a person gives once holds for every later pull request. "roles" is not an auth
word here: a product whose domain has roles (job roles, say) gated 23 ordinary merges
on that word alone. A project whose roles are permissions adds `high auth (^|/)roles?/`.
"""

import re

LEVELS = ("L0", "L1", "L2", "L3")
L2_PATHS = {
    "auth": r"(^|/)(auth|authn|authz|session|sessions|permissions?|rbac|oauth|identity|login|sso)(/|\.|_|-)",
    "tenancy": r"(^|/)(tenants?|tenancy|organi[sz]ations?)(/|\.|_|-)",
    "migration": r"(^|/)migrations?/|(^|/)drizzle/|\.sql$",
    "payments": r"(^|/)(billing|payments?|stripe|checkout|subscriptions?|invoices?|entitlements?)(/|\.|_|-)",
    "secrets": r"(^|/)\.env[^/]*$|(^|/)secrets?/",
    "uploads": r"(^|/)uploads?(/|\.|_|-)",
    "dependency": r"(^|/)(package\.json|pnpm-lock\.yaml|requirements[^/]*\.txt|pyproject\.toml)$",
    "conventions": r"(^|/)\.github/workflows/|(^|/)bitbucket-pipelines\.ya?ml$|(^|/)packages/(config|conventions)/|(^|/)Dockerfile[^/]*$",
}
_COMPILED = {name: re.compile(pattern) for name, pattern in L2_PATHS.items()}


def triggers(paths, rules=None):
    """The categories the paths trip. rules is the project's `runs/_risk.json`: a path a
    `low` pattern matches trips nothing, and a `high` pattern adds to its category."""
    rules = rules or {}
    low = [re.compile(p) for p in rules.get("low") or []]
    extra = [(name, re.compile(p)) for name, patterns in (rules.get("high") or {}).items() for p in patterns]
    found = set()
    for path in paths:
        if any(rule.search(path) for rule in low):
            continue
        found.update(name for name, rule in [*_COMPILED.items(), *extra] if rule.search(path))
    return sorted(found)


def raise_level(*levels):
    return max((level for level in levels if level), key=LEVELS.index)


PLAN_REASONS = ("auth", "data-model", "billing", "vendor", "infra", "irreversible")


def baseline_for(baseline, reason=None):
    """The plan's L2 stands only with a reason from the gate list. Without one the files
    the change touched decide, so a blanket L2 never holds an ordinary merge for a person."""
    return "L1" if baseline == "L2" and reason not in PLAN_REASONS else baseline


def level_for(paths, baseline, reviewer=None, reason=None, rules=None):
    return raise_level(baseline_for(baseline, reason), "L2" if triggers(paths, rules) else "L0", reviewer)
