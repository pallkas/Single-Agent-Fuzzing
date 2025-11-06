#!/bin/bash
# Run AFL++ Baseline vs AFL++ + PPO Comparison Experiment
# This script runs both fuzzing sessions simultaneously for fair comparison

set -e
set -o pipefail

WORKSPACE=~/fuzzing_workspace
DURATION_HOURS="${1:-2}"  # Default: 2 hours

# Validate the duration argument
if ! [[ "$DURATION_HOURS" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  echo "[!] Invalid duration hours: $DURATION_HOURS"
  echo "    Use a number (e.g. 2 or 0.5)"
  exit 1
fi

# Convert to seconds for timeout
DURATION_SECS=$(awk "BEGIN { printf \"%d\", $DURATION_HOURS * 3600 }")

echo "=========================================="
echo "AFL++ vs AFL++ + PPO Comparison Experiment"
echo "=========================================="
echo "Duration: $DURATION_HOURS hours (${DURATION_SECS} seconds)"
echo "Workspace: $WORKSPACE"
echo ""

# Check prerequisites
if [ ! -f "$WORKSPACE/target/spec_2006_64_bit/perlbench_base.amd64-m64-gcc42-nn" ]; then
    echo "[✗] Target binary not found!"
    echo "Run Phase 1 setup first"
    exit 1
fi

if [ ! -d "$WORKSPACE/seeds1" ] || [ -z "$(ls -A $WORKSPACE/seeds1)" ]; then
    echo "[✗] No input corpus found!"
    echo "Run the corpus generator first"
    exit 1
fi

# Clean previous outputs
echo "[*] Cleaning previous fuzzing outputs..."
rm -rf $WORKSPACE/outputs_baseline $WORKSPACE/outputs $WORKSPACE/metrics
mkdir -p $WORKSPACE/outputs_baseline $WORKSPACE/outputs $WORKSPACE/metrics

echo ""
echo "=========================================="
echo "Step 1: Starting AFL++ Baseline (No RL)"
echo "=========================================="
echo ""

# Start AFL++ baseline in background with timeout
timeout --preserve-status "${DURATION_SECS}s" \
  afl-fuzz -Q -i "$WORKSPACE/seeds1" -o "$WORKSPACE/outputs_baseline" -m none -t 2000 -- \
  "$WORKSPACE/target/spec_2006_64_bit/perlbench_base.amd64-m64-gcc42-nn" @@ \
  > "$WORKSPACE/afl_baseline.log" 2>&1 &

AFL_BASELINE_PID=$!
echo "[✓] AFL++ Baseline started (PID: $AFL_BASELINE_PID)"
echo "    Log: $WORKSPACE/afl_baseline.log"

sleep 10
if ! ps -p $AFL_BASELINE_PID > /dev/null; then
    echo "[✗] AFL++ Baseline failed to start!"
    echo "Check log: $WORKSPACE/afl_baseline.log"
    exit 1
fi

echo ""
echo "=========================================="
echo "Step 2: Starting AFL++ + PPO (RL-Enhanced)"
echo "=========================================="
echo ""

cd $WORKSPACE
source ppo_rl_env/bin/activate

# Run PPO fuzzer with same duration limit
timeout --preserve-status "${DURATION_SECS}s" \
  python3 ppo_afl_fuzzer.py > "$WORKSPACE/afl_ppo.log" 2>&1 &

AFL_PPO_PID=$!
echo "[✓] AFL++ + PPO started (PID: $AFL_PPO_PID)"
echo "    Log: $WORKSPACE/afl_ppo.log"

sleep 10
if ! ps -p $AFL_PPO_PID > /dev/null; then
    echo "[✗] AFL++ + PPO failed to start!"
    echo "Check log: $WORKSPACE/afl_ppo.log"
    kill $AFL_BASELINE_PID 2>/dev/null || true
    exit 1
fi

echo ""
echo "=========================================="
echo "Step 3: Monitoring Performance"
echo "=========================================="
echo ""

# Start monitor in background (non-fatal)
if [ -f "$WORKSPACE/fuzzing_metrics_visualizer.py" ]; then
    python3 "$WORKSPACE/fuzzing_metrics_visualizer.py" monitor --duration "$DURATION_SECS" \
      > "$WORKSPACE/metrics/monitor.log" 2>&1 || true &
    MONITOR_PID=$!
    echo "[✓] Performance monitor started (PID: $MONITOR_PID)"
else
    MONITOR_PID=""
    echo "[i] No metrics visualizer found — skipping monitor."
fi

echo ""
echo "Both fuzzing sessions are now running!"
echo "This will run for $DURATION_HOURS hours (${DURATION_SECS}s)."
echo ""
echo "You can:"
echo "  1. tail -f $WORKSPACE/afl_baseline.log"
echo "  2. tail -f $WORKSPACE/afl_ppo.log"
echo "  3. watch -n 10 'ps aux | grep afl-fuzz'"
echo ""
echo "Press Ctrl+C to stop the experiment early."
echo ""

cleanup() {
    echo ""
    echo "[*] Stopping experiment..."
    kill $AFL_BASELINE_PID 2>/dev/null || true
    kill $AFL_PPO_PID 2>/dev/null || true
    [ -n "${MONITOR_PID:-}" ] && kill $MONITOR_PID 2>/dev/null || true
    pkill -f "afl-fuzz" 2>/dev/null || true
    echo "[✓] All processes stopped"
    echo ""
    echo "[*] Generating final visualizations..."
    if [ -f "$WORKSPACE/fuzzing_metrics_visualizer.py" ]; then
        python3 "$WORKSPACE/fuzzing_metrics_visualizer.py" visualize || true
    fi
    echo ""
    echo "=========================================="
    echo "Experiment Complete!"
    echo "=========================================="
    echo "Results saved to:"
    echo "  - Metrics: $WORKSPACE/metrics/"
    echo "  - Baseline output: $WORKSPACE/outputs_baseline/"
    echo "  - RL output: $WORKSPACE/outputs/"
    echo ""
    echo "To view results:"
    echo "  ls -lh $WORKSPACE/metrics/"
    echo "=========================================="
}

trap cleanup EXIT

wait $AFL_BASELINE_PID || true
wait $AFL_PPO_PID || true
