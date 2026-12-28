# Shared by run.sh; tested in tests/unit/test_loadtest_lib.py.
#
# k6 exit codes: 0 = finished and all thresholds held, 99 = finished but a threshold was crossed,
# anything else = the test itself did not run properly (script error, setup failure, killed...).
FAILED_SCENARIOS=()

# check_k6 NAME EXIT_CODE [LOG]: a crossed threshold is recorded and the benchmark goes on (the other
# scenarios are still worth measuring); a broken k6 run stops everything, because its numbers mean nothing.
check_k6() {
  local name=$1 code=$2 log=${3:-}
  case "$code" in
    0) echo "k6 $name: thresholds held" ;;
    99) echo "k6 $name: THRESHOLDS CROSSED" >&2; FAILED_SCENARIOS+=("$name") ;;
    *)
      echo "k6 $name: k6 itself failed with exit code $code, stopping" >&2
      if [ -n "$log" ] && [ -f "$log" ]; then tail -n 20 "$log" >&2; fi
      exit "$code"
      ;;
  esac
}

# finish: exit 1 if any scenario crossed a threshold.
finish() {
  if [ "${#FAILED_SCENARIOS[@]}" -gt 0 ]; then
    echo "BENCHMARK FAILED, thresholds crossed in: ${FAILED_SCENARIOS[*]}" >&2
    exit 1
  fi
  echo "BENCHMARK PASSED"
}
