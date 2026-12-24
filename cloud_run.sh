#!/usr/bin/env bash
# One scheduled run in the Claude Code cloud: newest code and memory, digest, memory back to GitHub.
# The last line is always "RESULT: ..." so the scheduled session only has to report it.
# The full log goes to run.log, not to the session: every printed line stays in the session's
# context and makes each later run more expensive for the owner's Claude limits.
# Everything is inside main(): bash reads the whole function before running it, so the
# git checkout below can update this very file safely.
main() {
cd "$(dirname "$0")" || exit 1
export OPP_RUNNER=cloud PYTHONIOENCODING=utf-8

log="$PWD/run.log"
: > "$log"
git fetch -q origin main && git checkout -q -B main FETCH_HEAD >>"$log" 2>&1 || echo "warning: could not update to the newest main" >>"$log"

timeout 540 python3 -u -m agent.main >>"$log" 2>&1; status=$?
if [ $status -eq 124 ]; then
  python3 -c "from agent import main as m, store; m.notify_failure(store.load('meta.json', {}), 'запуск не уложился в 9 минут и остановлен. Что не успел, пришлю в следующий раз.')"
fi
python3 -m agent.gitstate cloud >>"$log" 2>&1; save=$?

if [ $status -ne 0 ] || [ $save -ne 0 ]; then
  grep -E "^  ! |Error|error" "$log" | tail -4   # a short reason, the rest stays in run.log
fi
if [ $status -eq 124 ]; then
  echo "RESULT: FAIL (timed out after 9 min)"
elif [ $status -ne 0 ]; then
  echo "RESULT: FAIL (exit $status)"
elif [ $save -ne 0 ]; then
  echo "RESULT: FAIL (memory not saved)"
elif grep -q "^SKIP:" "$log"; then
  echo "RESULT: SKIP (another run was less than 4 hours ago)"
else
  echo "RESULT: OK $(grep '^Done\.' "$log" | tail -1)"
fi
exit $(( status || save ))
}
main "$@"
exit $?
