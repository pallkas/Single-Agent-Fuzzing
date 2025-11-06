import os
import sys
import time
import json
import subprocess
import numpy as np
import torch
import torch.nn as nn
import torch.optim as optim
from torch.distributions import Categorical
from collections import deque
import random
from pathlib import Path
import shutil
import stat

# =============== Config ===============

class Config:
    # Paths
    FUZZING_WORKSPACE = os.path.expanduser("~/fuzzing_workspace/")
    TARGET_BINARY = os.path.join(FUZZING_WORKSPACE, "target/spec_2006_64_bit/perlbench_base.amd64-m64-gcc42-nn")
    INPUT_DIR = os.path.join(FUZZING_WORKSPACE, "seeds1/")
    OUTPUT_DIR = os.path.join(FUZZING_WORKSPACE, "outputs_dir")
    AFL_STATS_FILE = os.path.join(OUTPUT_DIR, "default/fuzzer_stats")

    # AFL++ Parameters
    AFL_TIMEOUT = "1000+"  # Timeout in ms (per-exec)
    AFL_MEMORY = "none"    # Memory limit

    # RL Hyperparameters
    LEARNING_RATE = 3e-4
    GAMMA = 0.99
    EPS_CLIP = 0.2
    K_EPOCHS = 4
    HIDDEN_DIM = 128

    # Training Parameters
    MAX_EPISODES = 10
    STEPS_PER_EPISODE = 100
    UPDATE_FREQUENCY = 20

    # Mutation Strategies (Actions)
    ACTIONS = [
        'bit_flip',
        'byte_flip',
        'arithmetic',
        'interesting_values',
        'dictionary',
        'havoc',
        'splice',
        'deterministic'
    ]

    # State Features
    STATE_DIM = 15
    ACTION_DIM = len(ACTIONS)

# =============== Helpers ===============

def _force_writable_and_retry(func, path, exc):
    """onerror handler for shutil.rmtree – flip perms then retry."""
    try:
        os.chmod(path, stat.S_IWUSR | stat.S_IREAD | stat.S_IXUSR)
    except Exception:
        pass
    try:
        func(path)
    except Exception:
        pass

def safe_cleanup(path: str):
    """Robustly remove a file/dir/symlink if present; never raise on missing."""
    try:
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path, onerror=_force_writable_and_retry)
    except FileNotFoundError:
        pass

def ensure_dir(p: str):
    os.makedirs(p, exist_ok=True)

# =============== AFL stats ===============

class AFLStatsParser:
    """Parse AFL++ fuzzer statistics"""

    @staticmethod
    def parse_stats(stats_file):
        stats = {}
        try:
            with open(stats_file, 'r') as f:
                for line in f:
                    if ':' in line:
                        key, value = line.strip().split(':', 1)
                        stats[key.strip()] = value.strip()
        except FileNotFoundError:
            return None
        return stats

    @staticmethod
    def extract_features(stats):
        """Extract relevant features from AFL stats"""
        if stats is None:
            return np.zeros(Config.STATE_DIM, dtype=np.float32)

        features = [
            float(stats.get('execs_done', 0)),
            float(stats.get('execs_per_sec', 0)),
            float(stats.get('paths_total', 0)),
            float(stats.get('paths_favored', 0)),
            float(stats.get('paths_found', 0)),
            float(stats.get('paths_imported', 0)),
            float(stats.get('max_depth', 0)),
            float(stats.get('cur_path', 0)),
            float(stats.get('pending_favs', 0)),
            float(stats.get('pending_total', 0)),
            float(stats.get('unique_crashes', 0)),
            float(stats.get('unique_hangs', 0)),
            float(stats.get('last_path', 0)),
            float(stats.get('last_crash', 0)),
            float(stats.get('last_hang', 0)),
        ]
        return np.array(features, dtype=np.float32)

# =============== PPO nets ===============

class ActorCritic(nn.Module):
    def __init__(self, state_dim, action_dim, hidden_dim):
        super().__init__()
        self.actor = nn.Sequential(
            nn.Linear(state_dim, hidden_dim), nn.ReLU(),
            nn.Linear(hidden_dim, hidden_dim), nn.ReLU(),
            nn.Linear(hidden_dim, action_dim),
            nn.Softmax(dim=-1)
        )
        self.critic = nn.Sequential(
            nn.Linear(state_dim, hidden_dim), nn.ReLU(),
            nn.Linear(hidden_dim, hidden_dim), nn.ReLU(),
            nn.Linear(hidden_dim, 1)
        )

    def forward(self, state):
        action_probs = self.actor(state)
        state_value = self.critic(state)
        return action_probs, state_value

    def act(self, state):
        state = torch.FloatTensor(state).unsqueeze(0)
        action_probs, _ = self.forward(state)
        dist = Categorical(action_probs)
        action = dist.sample()
        return action.item(), dist.log_prob(action).item()

    def evaluate(self, states, actions):
        action_probs, state_values = self.forward(states)
        dist = Categorical(action_probs)
        action_logprobs = dist.log_prob(actions)
        dist_entropy = dist.entropy()
        return action_logprobs, state_values.squeeze(), dist_entropy

class PPOAgent:
    def __init__(self, state_dim, action_dim, hidden_dim, lr):
        self.policy = ActorCritic(state_dim, action_dim, hidden_dim)
        self.optimizer = optim.Adam(self.policy.parameters(), lr=lr)
        self.policy_old = ActorCritic(state_dim, action_dim, hidden_dim)
        self.policy_old.load_state_dict(self.policy.state_dict())
        self.MseLoss = nn.MSELoss()
        self.memory_states, self.memory_actions = [], []
        self.memory_logprobs, self.memory_rewards, self.memory_dones = [], [], []

    def select_action(self, state):
        return self.policy_old.act(state)

    def store_transition(self, state, action, logprob, reward, done):
        self.memory_states.append(state)
        self.memory_actions.append(action)
        self.memory_logprobs.append(logprob)
        self.memory_rewards.append(reward)
        self.memory_dones.append(done)

    def clear_memory(self):
        self.memory_states.clear(); self.memory_actions.clear()
        self.memory_logprobs.clear(); self.memory_rewards.clear(); self.memory_dones.clear()

    def update(self):
        old_states = torch.FloatTensor(np.array(self.memory_states))
        old_actions = torch.LongTensor(self.memory_actions)
        old_logprobs = torch.FloatTensor(self.memory_logprobs)

        # rewards-to-go
        rewards = []
        discounted = 0.0
        for r, done in zip(reversed(self.memory_rewards), reversed(self.memory_dones)):
            if done: discounted = 0.0
            discounted = r + Config.GAMMA * discounted
            rewards.insert(0, discounted)
        rewards = torch.FloatTensor(rewards)
        rewards = (rewards - rewards.mean()) / (rewards.std() + 1e-7)

        for _ in range(Config.K_EPOCHS):
            logprobs, state_values, dist_entropy = self.policy.evaluate(old_states, old_actions)
            ratios = torch.exp(logprobs - old_logprobs.detach())
            advantages = rewards - state_values.detach()
            surr1 = ratios * advantages
            surr2 = torch.clamp(ratios, 1 - Config.EPS_CLIP, 1 + Config.EPS_CLIP) * advantages
            loss = -torch.min(surr1, surr2) + 0.5 * self.MseLoss(state_values, rewards) - 0.01 * dist_entropy
            self.optimizer.zero_grad()
            loss.mean().backward()
            self.optimizer.step()

        self.policy_old.load_state_dict(self.policy.state_dict())
        self.clear_memory()

    def save_model(self, path):
        torch.save({
            'policy_state_dict': self.policy.state_dict(),
            'optimizer_state_dict': self.optimizer.state_dict()
        }, path)
        print(f"Model saved to {path}")

    def load_model(self, path):
        ckpt = torch.load(path, map_location="cpu")
        self.policy.load_state_dict(ckpt['policy_state_dict'])
        self.policy_old.load_state_dict(ckpt['policy_state_dict'])
        self.optimizer.load_state_dict(ckpt['optimizer_state_dict'])
        print(f"Model loaded from {path}")

# =============== AFL env ===============

class AFLFuzzingEnvironment:
    """Environment wrapper for AFL++ fuzzing"""

    def __init__(self):
        self.stats_parser = AFLStatsParser()
        self.previous_crashes = 0
        self.previous_paths = 0
        self.previous_hangs = 0
        self.afl_process = None

    def start_afl(self, mutation_strategy):
        """Start AFL++ fuzzing with specific mutation strategy"""
        self.stop_afl()

        afl_cmd = self._build_afl_command(mutation_strategy)

        # Launch without shell=True; log to files to avoid PIPE deadlocks
        log_dir = os.path.join(Config.OUTPUT_DIR, "logs")
        ensure_dir(log_dir)
        stdout_log = open(os.path.join(log_dir, f"afl_{mutation_strategy}.out"), "ab", buffering=0)
        stderr_log = open(os.path.join(log_dir, f"afl_{mutation_strategy}.err"), "ab", buffering=0)

        try:
            self.afl_process = subprocess.Popen(
                afl_cmd,
                stdout=stdout_log,
                stderr=stderr_log
            )
            print(f"Started AFL++ with strategy: {mutation_strategy}")
            return True
        except Exception as e:
            print(f"Error starting AFL++: {e}")
            return False

    def _build_afl_command(self, mutation_strategy):
        """
        Build afl-fuzz command (list form).
        NOTE: Your original code used 'base64 -d -in @@' after the target.
        Keep that if you truly want the target invoked that way.
        """
        cmd = [
            "afl-fuzz",
            "-Q",
            "-i", Config.INPUT_DIR,
            "-o", Config.OUTPUT_DIR,
        ]
        # Optional: memory/timeout if you want them active
        if Config.AFL_MEMORY and Config.AFL_MEMORY != "default":
            cmd += ["-m", str(Config.AFL_MEMORY)]
        if Config.AFL_TIMEOUT:
            cmd += ["-t", str(Config.AFL_TIMEOUT)]

        # Strategy flags (preserve your mapping)
        strategy_flags = {
            'deterministic': ['-D'],
            'havoc': [],
            'splice': ['-S', 'ppo_slave'],   # note: -S expects an ID; give a label
            'dictionary': ['-x', 'dictionary.txt'],
            'bit_flip': [],
            'byte_flip': [],
            'arithmetic': [],
            'interesting_values': [],
        }
        cmd += strategy_flags.get(mutation_strategy, [])

        # After -- comes the target + args exactly as you had:
        # If your binary expects a file path: keep '@@'
        cmd += ["--", Config.TARGET_BINARY, "base64", "-d", "-in", "@@"]
        return cmd

    def stop_afl(self):
        """Stop AFL++ process (if any)"""
        if self.afl_process is None:
            return
        try:
            self.afl_process.terminate()
            try:
                self.afl_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.afl_process.kill()
        finally:
            self.afl_process = None

    def get_state(self):
        stats = self.stats_parser.parse_stats(Config.AFL_STATS_FILE)
        return self.stats_parser.extract_features(stats)

    def calculate_reward(self):
        stats = self.stats_parser.parse_stats(Config.AFL_STATS_FILE)
        if stats is None:
            return 0.0

        current_crashes = int(stats.get('unique_crashes', 0))
        current_paths = int(stats.get('paths_total', 0))
        current_hangs = int(stats.get('unique_hangs', 0))
        exec_speed = float(stats.get('execs_per_sec', 0))

        crash_reward = (current_crashes - self.previous_crashes) * 100
        path_reward = (current_paths - self.previous_paths) * 1
        hang_reward = (current_hangs - self.previous_hangs) * 10
        speed_reward = exec_speed * 0.001

        self.previous_crashes = current_crashes
        self.previous_paths = current_paths
        self.previous_hangs = current_hangs

        return crash_reward + path_reward + hang_reward + speed_reward

    def reset(self):
        """Reset environment & output dir safely"""
        self.stop_afl()
        self.previous_crashes = 0
        self.previous_paths = 0
        self.previous_hangs = 0

        # SAFE CLEANUP instead of rm -rf
        safe_cleanup(Config.OUTPUT_DIR)
        ensure_dir(Config.OUTPUT_DIR)

        return self.get_state()

# =============== Training loop ===============

def train_rl_fuzzer():
    print("=" * 60)
    print("PPO RL-Guided AFL++ Fuzzer")
    print("=" * 60)

    env = AFLFuzzingEnvironment()
    agent = PPOAgent(Config.STATE_DIM, Config.ACTION_DIM, Config.HIDDEN_DIM, Config.LEARNING_RATE)

    episode_rewards = []
    checkpoint_dir = os.path.join(Config.FUZZING_WORKSPACE, "checkpoints")
    ensure_dir(checkpoint_dir)

    print(f"\nStarting training for {Config.MAX_EPISODES} episodes...")
    print(f"Available actions: {Config.ACTIONS}\n")

    for episode in range(1, Config.MAX_EPISODES + 1):
        state = env.reset()
        episode_reward = 0.0

        print(f"\n{'='*60}")
        print(f"Episode {episode}/{Config.MAX_EPISODES}")
        print(f"{'='*60}")

        for step in range(Config.STEPS_PER_EPISODE):
            action, action_logprob = agent.select_action(state)
            mutation_strategy = Config.ACTIONS[action]

            # Start AFL with chosen strategy
            env.start_afl(mutation_strategy)

            # Let AFL run a bit (tune as needed)
            time.sleep(5)

            next_state = env.get_state()
            reward = env.calculate_reward()
            done = (step == Config.STEPS_PER_EPISODE - 1)

            agent.store_transition(state, action, action_logprob, reward, done)
            state = next_state
            episode_reward += reward

            print(f"Step {step+1}/{Config.STEPS_PER_EPISODE} | "
                  f"Action: {mutation_strategy} | Reward: {reward:.2f}")

            if (step + 1) % Config.UPDATE_FREQUENCY == 0:
                agent.update()
                print("  -> Policy updated")

        env.stop_afl()
        episode_rewards.append(episode_reward)

        if episode % 10 == 0:
            ckpt = os.path.join(checkpoint_dir, f"ppo_checkpoint_ep{episode}.pth")
            agent.save_model(ckpt)

        print(f"\nEpisode {episode} Summary:")
        print(f"  Total Reward: {episode_reward:.2f}")
        print(f"  Average Reward (last 10): {np.mean(episode_rewards[-10:]):.2f}")

    final_model = os.path.join(checkpoint_dir, "ppo_final_model.pth")
    agent.save_model(final_model)

    print("\n" + "="*60)
    print("Training completed!")
    print("="*60)

# =============== Main ===============

if __name__ == "__main__":
    ensure_dir(Config.FUZZING_WORKSPACE)
    ensure_dir(Config.INPUT_DIR)

    if not os.path.exists(Config.TARGET_BINARY):
        print(f"Error: Target binary not found at {Config.TARGET_BINARY}")
        sys.exit(1)

    try:
        train_rl_fuzzer()
    except KeyboardInterrupt:
        print("\n\nTraining interrupted by user.")
        sys.exit(0)
    except Exception as e:
        print(f"\nError during training: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
