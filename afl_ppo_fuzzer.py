#!/usr/bin/env python3
"""
AFL++ with PPO Reinforcement Learning Fuzzer
Intelligent fuzzing for better crash discovery and code coverage
"""


import os
import sys
import subprocess
import time
import json
import random
import string
import struct
from pathlib import Path
from dataclasses import dataclass
from typing import List, Dict, Tuple, Optional
import numpy as np
import argparse
from collections import deque

# Try to import torch for PPO, gracefully degrade if not available
try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    from torch.distributions import Categorical
    TORCH_AVAILABLE = True
except ImportError:
    TORCH_AVAILABLE = False
    print("WARNING: PyTorch not available. PPO mode will be disabled.")
    print("Install with: pip install torch")


@dataclass
class FuzzConfig:
    """Configuration for fuzzing session"""
    afl_path: str = "/usr/local/bin/afl-fuzz"
    target_binary: str = "~/fuzzing_workspace/targets/openssl"
    input_dir: str = "./seeds"
    output_dir: str = "./afl_output"
    qemu_mode: bool = True
    timeout: int = 1000
    memory_limit: int = 512
    use_ppo: bool = False
    ppo_update_interval: int = 100
    num_seeds: int = 20


class PPONetwork(nn.Module):
    """PPO Actor-Critic Network for learning fuzzing strategies"""
    def __init__(self, state_dim: int, action_dim: int):
        super(PPONetwork, self).__init__()
        
        self.actor = nn.Sequential(
            nn.Linear(state_dim, 128),
            nn.ReLU(),
            nn.Linear(128, 64),
            nn.ReLU(),
            nn.Linear(64, action_dim),
            nn.Softmax(dim=-1)
        )
        
        self.critic = nn.Sequential(
            nn.Linear(state_dim, 128),
            nn.ReLU(),
            nn.Linear(128, 64),
            nn.ReLU(),
            nn.Linear(64, 1)
        )
    
    def forward(self, state):
        return self.actor(state), self.critic(state)
    
    def get_action(self, state):
        probs, value = self.forward(state)
        dist = Categorical(probs)
        action = dist.sample()
        return action.item(), dist.log_prob(action), value


class PPOAgent:
    """PPO Agent for intelligent fuzzing decisions"""
    def __init__(self, state_dim: int = 10, action_dim: int = 8):
        if not TORCH_AVAILABLE:
            raise RuntimeError("PyTorch is required for PPO mode")
        
        self.network = PPONetwork(state_dim, action_dim)
        self.optimizer = optim.Adam(self.network.parameters(), lr=3e-4)
        
        self.gamma = 0.99
        self.epsilon = 0.2
        self.c1 = 0.5  # Value loss coefficient
        self.c2 = 0.01  # Entropy coefficient
        
        self.memory = []
        self.actions = [
            "havoc",
            "splice",
            "dict",
            "arith",
            "interest",
            "bitflip",
            "byte",
            "cmplog"
        ]
    
    def get_state_from_stats(self, stats: Dict) -> torch.Tensor:
        """Convert AFL++ stats to state vector"""
        state = [
            stats.get('paths_total', 0) / 10000.0,
            stats.get('pending_total', 0) / 1000.0,
            stats.get('crashes_unique', 0) / 100.0,
            stats.get('hangs_unique', 0) / 100.0,
            stats.get('execs_per_sec', 0) / 1000.0,
            stats.get('bitmap_cvg', 0) / 100.0,
            stats.get('stability', 0) / 100.0,
            stats.get('cycles_done', 0) / 10.0,
            stats.get('corpus_count', 0) / 1000.0,
            stats.get('saved_crashes', 0) / 50.0,
        ]
        return torch.FloatTensor(state)
    
    def select_action(self, state: torch.Tensor) -> Tuple[int, torch.Tensor, torch.Tensor]:
        """Select action using current policy"""
        action, log_prob, value = self.network.get_action(state)
        self.memory.append({
            'state': state,
            'action': action,
            'log_prob': log_prob,
            'value': value
        })
        return action, log_prob, value
    
    def compute_returns(self, rewards: List[float]) -> List[float]:
        """Compute discounted returns"""
        returns = []
        R = 0
        for r in reversed(rewards):
            R = r + self.gamma * R
            returns.insert(0, R)
        return returns
    
    def update(self, rewards: List[float]):
        """Update policy using PPO"""
        if len(self.memory) == 0:
            return
        
        returns = self.compute_returns(rewards)
        returns = torch.FloatTensor(returns)
        returns = (returns - returns.mean()) / (returns.std() + 1e-8)
        
        for i, mem in enumerate(self.memory):
            state = mem['state']
            action = mem['action']
            old_log_prob = mem['log_prob']
            old_value = mem['value']
            
            # Get new predictions
            probs, value = self.network(state)
            dist = Categorical(probs)
            new_log_prob = dist.log_prob(torch.tensor(action))
            entropy = dist.entropy()
            
            # Compute ratios
            ratio = torch.exp(new_log_prob - old_log_prob.detach())
            
            # Compute advantages
            advantage = returns[i] - old_value.detach()
            
            # PPO objective
            surr1 = ratio * advantage
            surr2 = torch.clamp(ratio, 1 - self.epsilon, 1 + self.epsilon) * advantage
            
            actor_loss = -torch.min(surr1, surr2)
            critic_loss = self.c1 * (returns[i] - value).pow(2)
            entropy_loss = -self.c2 * entropy
            
            loss = actor_loss + critic_loss + entropy_loss
            
            self.optimizer.zero_grad()
            loss.backward()
            self.optimizer.step()
        
        self.memory.clear()


class SeedGenerator:
    """Generate diverse seeds for fuzzing"""
    
    @staticmethod
    def generate_random_text(size: int = 1024) -> bytes:
        """Generate random text data"""
        chars = string.ascii_letters + string.digits + string.punctuation + " \n\t"
        return ''.join(random.choices(chars, k=size)).encode()
    
    @staticmethod
    def generate_structured_perl(size: int = 512) -> bytes:
        """Generate Perl-like code structures"""
        templates = [
            b'#!/usr/bin/perl\nprint "Hello World\\n";\n',
            b'use strict;\nuse warnings;\nmy $var = "test";\nprint $var;\n',
            b'for (my $i=0; $i<10; $i++) { print $i; }\n',
            b'sub test { my $arg = shift; return $arg * 2; }\n',
            b'my @array = (1, 2, 3, 4, 5);\nforeach (@array) { print; }\n',
            b'if ($x > 5) { print "big"; } else { print "small"; }\n',
            b'while (<>) { chomp; print; }\n',
            b'my %hash = ("a" => 1, "b" => 2);\nprint $hash{"a"};\n',
        ]
        seed = random.choice(templates)
        # Pad or mutate to desired size
        while len(seed) < size:
            seed += random.choice(templates)
        return seed[:size]
    
    @staticmethod
    def generate_binary_data(size: int = 256) -> bytes:
        """Generate binary data with interesting patterns"""
        data = bytearray()
        patterns = [
            b'\x00' * 16,
            b'\xff' * 16,
            b'\x00\xff' * 8,
            struct.pack('<I', 0x41414141),
            struct.pack('<Q', 0xdeadbeefcafebabe),
            b'A' * 16,
        ]
        while len(data) < size:
            data.extend(random.choice(patterns))
        return bytes(data[:size])
    
    @staticmethod
    def generate_edge_cases() -> List[bytes]:
        """Generate edge case inputs"""
        return [
            b'',  # Empty
            b'A',  # Single byte
            b'A' * 1024,  # Large repeated
            b'\x00' * 256,  # Null bytes
            b'\xff' * 256,  # Max bytes
            b'%s' * 100,  # Format strings
            b'../../../etc/passwd',  # Path traversal
            b'${IFS}',  # Command injection
            b'<script>alert(1)</script>',  # XSS
            b"'; DROP TABLE--",  # SQL injection
        ]
    
    def generate_seeds(self, output_dir: str, num_seeds: int = 20):
        """Generate diverse seed files"""
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        
        print(f"[*] Generating {num_seeds} seed files in {output_dir}")
        
        # Generate edge cases
        edge_cases = self.generate_edge_cases()
        for i, data in enumerate(edge_cases):
            with open(f"{output_dir}/edge_{i:03d}", "wb") as f:
                f.write(data)
        
        # Generate random seeds
        for i in range(num_seeds - len(edge_cases)):
            seed_type = random.choice(['text', 'perl', 'binary'])
            
            if seed_type == 'text':
                data = self.generate_random_text(random.randint(100, 2048))
            elif seed_type == 'perl':
                data = self.generate_structured_perl(random.randint(100, 1024))
            else:
                data = self.generate_binary_data(random.randint(50, 512))
            
            filename = f"{output_dir}/seed_{seed_type}_{i:03d}"
            with open(filename, "wb") as f:
                f.write(data)
        
        print(f"[+] Generated {len(os.listdir(output_dir))} seed files")


class AFLFuzzer:
    """AFL++ Fuzzer controller"""
    
    def __init__(self, config: FuzzConfig):
        self.config = config
        self.process = None
        self.ppo_agent = None
        
        if config.use_ppo and TORCH_AVAILABLE:
            self.ppo_agent = PPOAgent()
            print("[+] PPO agent initialized")
    
    def validate_setup(self) -> bool:
        """Validate AFL++ and target binary setup"""
        if not os.path.exists(self.config.afl_path):
            print(f"[!] AFL++ not found at {self.config.afl_path}")
            return False
        
        if not os.path.exists(self.config.target_binary):
            print(f"[!] Target binary not found: {self.config.target_binary}")
            return False
        
        if not os.path.exists(self.config.input_dir):
            print(f"[!] Input directory not found: {self.config.input_dir}")
            return False
        
        if len(os.listdir(self.config.input_dir)) == 0:
            print(f"[!] Input directory is empty: {self.config.input_dir}")
            return False
        
        return True
    
    def build_afl_command(self, extra_args: List[str] = None) -> List[str]:
        """Build AFL++ command with QEMU mode"""
        cmd = [
            self.config.afl_path,
            "-i", self.config.input_dir,
            "-o", self.config.output_dir,
            "-Q",  # QEMU mode
            "-m", str(self.config.memory_limit),
            "-t", str(self.config.timeout),
        ]
        
        if extra_args:
            cmd.extend(extra_args)
        
        cmd.extend(["--", self.config.target_binary])
        
        return cmd
    
    def parse_fuzzer_stats(self) -> Dict:
        """Parse AFL++ fuzzer_stats file"""
        stats_file = os.path.join(self.config.output_dir, "default", "fuzzer_stats")
        stats = {}
        
        if not os.path.exists(stats_file):
            return stats
        
        try:
            with open(stats_file, 'r') as f:
                for line in f:
                    if ':' in line:
                        key, value = line.strip().split(':', 1)
                        key = key.strip()
                        value = value.strip()
                        try:
                            if value.isdigit():
                                stats[key] = int(value)
                            elif '%' in value:
                                stats[key] = float(value.replace('%', ''))
                            else:
                                stats[key] = value
                        except:
                            stats[key] = value
        except Exception as e:
            print(f"[!] Error parsing stats: {e}")
        
        return stats
    
    def compute_reward(self, prev_stats: Dict, curr_stats: Dict) -> float:
        """Compute reward for PPO based on fuzzing progress"""
        reward = 0.0
        
        # Reward for new crashes
        crash_delta = curr_stats.get('crashes_unique', 0) - prev_stats.get('crashes_unique', 0)
        reward += crash_delta * 10.0
        
        # Reward for new paths
        path_delta = curr_stats.get('paths_total', 0) - prev_stats.get('paths_total', 0)
        reward += path_delta * 0.1
        
        # Reward for coverage increase
        cov_delta = curr_stats.get('bitmap_cvg', 0) - prev_stats.get('bitmap_cvg', 0)
        reward += cov_delta * 5.0
        
        # Reward for exec speed
        execs = curr_stats.get('execs_per_sec', 0)
        reward += execs * 0.001
        
        return reward
    
    def run_standard_afl(self):
        """Run standard AFL++ fuzzing"""
        print("[*] Starting standard AFL++ fuzzing session")
        print(f"[*] Target: {self.config.target_binary}")
        print(f"[*] Seeds: {self.config.input_dir}")
        print(f"[*] Output: {self.config.output_dir}")
        print(f"[*] QEMU Mode: Enabled")
        
        cmd = self.build_afl_command()
        print(f"[*] Command: {' '.join(cmd)}")
        
        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True
            )
            
            print("[+] AFL++ started. Press Ctrl+C to stop.")
            print("[*] Monitoring fuzzer progress...")
            
            while True:
                time.sleep(10)
                stats = self.parse_fuzzer_stats()
                if stats:
                    print(f"\n[Stats] Paths: {stats.get('paths_total', 0)} | "
                          f"Crashes: {stats.get('crashes_unique', 0)} | "
                          f"Hangs: {stats.get('hangs_unique', 0)} | "
                          f"Execs/sec: {stats.get('execs_per_sec', 0)} | "
                          f"Coverage: {stats.get('bitmap_cvg', 0)}%")
        
        except KeyboardInterrupt:
            print("\n[*] Stopping fuzzer...")
            if self.process:
                self.process.terminate()
                self.process.wait()
            print("[+] Fuzzer stopped")
    
    def run_ppo_enhanced_afl(self):
        """Run AFL++ with PPO-guided fuzzing strategies"""
        if not self.ppo_agent:
            print("[!] PPO agent not available. Install PyTorch first.")
            return
        
        print("[*] Starting PPO-enhanced AFL++ fuzzing")
        print(f"[*] PPO will adapt fuzzing strategies based on feedback")
        
        # Start AFL++ in background
        cmd = self.build_afl_command()
        self.process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        
        print("[+] AFL++ started with PPO guidance")
        
        prev_stats = {}
        rewards = []
        iteration = 0
        
        try:
            while True:
                time.sleep(5)
                
                # Get current stats
                curr_stats = self.parse_fuzzer_stats()
                
                if curr_stats:
                    # Get state and select action
                    state = self.ppo_agent.get_state_from_stats(curr_stats)
                    action_idx, log_prob, value = self.ppo_agent.select_action(state)
                    action = self.ppo_agent.actions[action_idx]
                    
                    # Compute reward
                    if prev_stats:
                        reward = self.compute_reward(prev_stats, curr_stats)
                        rewards.append(reward)
                    
                    # Update PPO periodically
                    iteration += 1
                    if iteration % self.config.ppo_update_interval == 0 and len(rewards) > 0:
                        self.ppo_agent.update(rewards)
                        rewards.clear()
                        print(f"[PPO] Updated policy at iteration {iteration}")
                    
                    print(f"\n[Stats] Paths: {curr_stats.get('paths_total', 0)} | "
                          f"Crashes: {curr_stats.get('crashes_unique', 0)} | "
                          f"Coverage: {curr_stats.get('bitmap_cvg', 0)}% | "
                          f"PPO Action: {action}")
                    
                    prev_stats = curr_stats.copy()
        
        except KeyboardInterrupt:
            print("\n[*] Stopping PPO-enhanced fuzzer...")
            if self.process:
                self.process.terminate()
                self.process.wait()
            print("[+] Fuzzer stopped")


def main():
    parser = argparse.ArgumentParser(
        description="AFL++ with PPO Reinforcement Learning Fuzzer"
    )
    parser.add_argument("--afl-path", default="/usr/local/bin/afl-fuzz",
                        help="Path to afl-fuzz binary")
    parser.add_argument("--target", default="spec_2006_32_bit/perlbench_base.i386-m32-gcc42-nn",
                        help="Target binary to fuzz")
    parser.add_argument("--input", default="./seeds",
                        help="Input seeds directory")
    parser.add_argument("--output", default="./afl_output",
                        help="Output directory for AFL++")
    parser.add_argument("--timeout", type=int, default=1000,
                        help="Timeout in ms")
    parser.add_argument("--memory", type=int, default=512,
                        help="Memory limit in MB")
    parser.add_argument("--mode", choices=["standard", "ppo", "generate-seeds"],
                        default="standard",
                        help="Fuzzing mode")
    parser.add_argument("--num-seeds", type=int, default=20,
                        help="Number of seeds to generate")
    
    args = parser.parse_args()
    
    print("=" * 60)
    print("AFL++ with PPO Intelligent Fuzzer")
    print("=" * 60)
    
    # Handle seed generation
    if args.mode == "generate-seeds":
        generator = SeedGenerator()
        generator.generate_seeds(args.input, args.num_seeds)
        return
    
    # Configure fuzzer
    config = FuzzConfig(
        afl_path=args.afl_path,
        target_binary=args.target,
        input_dir=args.input,
        output_dir=args.output,
        timeout=args.timeout,
        memory_limit=args.memory,
        use_ppo=(args.mode == "ppo")
    )
    
    fuzzer = AFLFuzzer(config)
    
    # Validate setup
    if not fuzzer.validate_setup():
        print("\n[!] Setup validation failed. Please check your configuration.")
        sys.exit(1)
    
    print("[+] Setup validated successfully")
    
    # Run fuzzer
    if args.mode == "ppo":
        if not TORCH_AVAILABLE:
            print("[!] PyTorch not installed. PPO mode requires PyTorch.")
            print("[!] Install with: pip install torch")
            sys.exit(1)
        fuzzer.run_ppo_enhanced_afl()
    else:
        fuzzer.run_standard_afl()


if __name__ == "__main__":
    main()
