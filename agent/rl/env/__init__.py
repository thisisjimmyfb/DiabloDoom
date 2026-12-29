"""Gymnasium environment for DiabloDoom running under -rlenv.

    import gymnasium as gym
    import env
    env = gym.make("DiabloDoom-v0")

See agent/rl/SPEC.md for the design and README.md for usage.
"""

from gymnasium.envs.registration import register

from .engine import Engine, EngineConfig, EngineError, cleanup_stale
from .env import ACTIONS, N_ACTIONS, DiabloDoomEnv, EnvConfig, RewardConfig, action, action_name, command, goal_dist

register(id="DiabloDoom-v0", entry_point="env.env:DiabloDoomEnv")

__all__ = ["ACTIONS", "N_ACTIONS", "action", "action_name", "command", "DiabloDoomEnv", "EnvConfig", "RewardConfig",
           "Engine", "EngineConfig", "EngineError", "cleanup_stale", "goal_dist"]
