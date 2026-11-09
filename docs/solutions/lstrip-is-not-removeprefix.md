---
title: lstrip("./") let every dotfile past the integrity guard
date: 2026-11-09
tags: [python, security, guard, hooks, strings]
severity: high
---

# Problem

The `PreToolUse` guard protects paths listed in `[guard].protected`, and
`.github/` is protected unconditionally — an agent that can edit a CI workflow
can make the gate say whatever it likes. A test writing to
`.github/workflows/ci.yml` was allowed through.

So were `.swiftlint.yml`, `.gitignore`, and every other dotfile, including any a
repo listed itself.

# Root Cause

The path normaliser ended with:

```python
return str(candidate).lstrip("./")
```

The intent was "drop a leading `./`". `str.lstrip` does not take a prefix. It
takes a **set of characters** and removes any of them, repeatedly, from the
front:

```
'.github/workflows/ci.yml'  ->  'github/workflows/ci.yml'
'.swiftlint.yml'            ->  'swiftlint.yml'
'.gitignore'                ->  'gitignore'
'./src/x.py'                ->  'src/x.py'     # the only case that worked
```

The one input it was tested against — `./src/x.py` — is also the only one it
handles correctly, which is why it looked right.

`.github/workflows/ci.yml` arrived at the protected-path comparison as
`github/workflows/ci.yml`, matched nothing, and was allowed.

This bug was inherited verbatim from `harness/hooks/guard.py` in
`~/dev/shipular-harness`, where it is still live. Any repo relying on that hook
to protect a dotfile is not protected.

# Solution

```python
# `removeprefix`, NOT `lstrip("./")`. lstrip takes a SET of characters, so it
# eats the leading dot of every dotfile.
return str(candidate).removeprefix("./")
```

`str.removeprefix` (Python 3.9+) does what `lstrip` was being asked to do.

# Prevention

`tests/test_guard_hook.py` parametrises the protected-path test over five
paths, one of which is `.github/workflows/ci.yml`. That is what caught it — the
single-path version of the same test passed.

The durable rules:

- **`lstrip`/`rstrip` with a multi-character argument is almost always a bug.**
  If the argument is a prefix or suffix rather than a character set, the
  function wanted is `removeprefix`/`removesuffix`. Reach for those by default
  and let `strip` handle whitespace only.
- **Parametrise a path-handling test over an awkward set**, not one happy
  example: a dotfile, a nested path, an absolute path, a name that merely
  *starts with* a protected name (`TestPlansReadme.md` is not inside
  `TestPlans/`). All four are now in the suite.

Worth noting what did not fail: `src/integrity.py` compares paths through `git
diff -- <path>`, so it never normalises anything by hand and was unaffected. The
two-layer design held — the hook would have let the edit through, and the gate
would still have rejected the shift afterwards. That is the argument for having
both, written down before it was needed.

# Related

- `docs/harness-merge-plan.md` — the two-layer guard/gate design.
- `~/dev/shipular-harness/harness/hooks/guard.py` — still carries this bug.
