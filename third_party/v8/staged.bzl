"""Require a staged archive and binding before running a binary probe."""

def _staged_file_impl(ctx):
    fail("%s requires a staged file from build/v8/smoke.py" % ctx.name)

staged_file = repository_rule(implementation = _staged_file_impl)
