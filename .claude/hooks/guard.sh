#!/bin/bash
# Block edits to generated or secret files, and content that looks like a secret.
in=$(cat)
f=$(jq -r '.tool_input.file_path // ""' <<<"$in")
txt=$(jq -r '[.tool_input.content, .tool_input.new_string, (.tool_input.edits // [] | .[].new_string)]
             | map(select(.)) | join("\n")' <<<"$in")
case "$f" in
  */.env|*.env|*/uv.lock*)
    echo "Blocked: $f is generated or holds secrets (see CLAUDE.md)" >&2; exit 2 ;;
esac
if grep -qE 'sk-ant-[A-Za-z0-9_-]{10,}|sk-[A-Za-z0-9]{32,}|pplx-[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|[0-9]{8,10}:[A-Za-z0-9_-]{35}|-----BEGIN [A-Z ]*PRIVATE KEY|Bearer [A-Za-z0-9._~+/=-]{20,}' <<<"$txt"; then
  echo "Blocked: this edit looks like it contains a secret" >&2; exit 2
fi
