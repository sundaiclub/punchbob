import random
import time
import subprocess
import threading
from typing import Dict, List, Optional
import os
import pygame
PYGAME_AVAILABLE = True


from database import Database
from services.hit_sounds import HitSoundPlayer

class PunchHandler:
    """
    Handles real-time punch detection and response selection.

    Features:
    - 3 feedback modes: voice grunts, hit sounds, or silent
    - Combo detection (punches within 2 seconds)
    - Trash talk after combo ends

    Target latency: <200ms from punch to audio playback.
    """

    def __init__(self, db: Database, character_id: int, session_id: int,
                 feedback_mode: str = 'grunts', data_dir: str = '../data'):
        """
        Args:
            feedback_mode: 'grunts' (voice), 'hit_sounds' (cinematic), or 'silent'
        """
        self.db = db
        self.character_id = character_id
        self.session_id = session_id
        self.feedback_mode = feedback_mode
        self.data_dir = data_dir

        # Initialize audio mixer if available
        if PYGAME_AVAILABLE:
            try:
                if not pygame.mixer.get_init():
                    # 44.1kHz, 16-bit, stereo, 512 sample buffer (low latency)
                    pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=512)
                    print("🔊 Audio mixer initialized (low latency)")
            except Exception as e:
                print(f"⚠️  Failed to initialize audio mixer: {e}")

        self.sound_assets = {}  # Cache for pygame Sound objects: path -> Sound

        # Cache all responses for this character (trash talk)
        self.response_cache = self._load_response_cache()
        self.grunt_cache = self._load_grunt_cache()
        self.hit_sound_player = HitSoundPlayer(data_dir) if feedback_mode == 'hit_sounds' else None
        
        # Preload sounds into memory
        self._preload_character_sounds()
        if self.hit_sound_player:
            self._preload_hit_sounds()

        self.recent_responses = []  # Track to avoid repetition
        self.max_recent = 5  # Remember last 5 responses

        # Combo detection
        self.combo_punches = []
        self.combo_timeout = 2.0  # seconds between punches to consider combo
        self.combo_timer = None

        # Audio player
        self.audio_lock = threading.Lock()
        self.current_process = None

    def _preload_sound(self, path: str):
        """Load a sound file into memory for instant playback"""
        if not PYGAME_AVAILABLE or not os.path.exists(path):
            return

        if path not in self.sound_assets:
            try:
                self.sound_assets[path] = pygame.mixer.Sound(path)
            except Exception as e:
                print(f"⚠️  Could not load sound {path}: {e}")

    def _preload_character_sounds(self):
        """Preload all character grunts and responses"""
        print("  Loading character sounds into memory...")
        count = 0
        
        # Load grunts
        for level in self.grunt_cache:
            for grunt in self.grunt_cache[level]:
                self._preload_sound(grunt['audio_path'])
                count += 1
                
        # Load trash talk responses
        for tier in self.response_cache:
            for response in self.response_cache[tier]:
                self._preload_sound(response['audio_path'])
                count += 1
                
        print(f"  ✓ Preloaded {count} character sounds")

    def _preload_hit_sounds(self):
        """Preload generic hit sounds"""
        if not self.hit_sound_player:
            return
            
        print("  Loading hit sounds into memory...")
        count = 0
        cache = self.hit_sound_player.sound_cache
        for level in cache:
            for path in cache[level]:
                self._preload_sound(path)
                count += 1
        print(f"  ✓ Preloaded {count} hit sounds")

    def _load_response_cache(self) -> Dict[int, List[Dict]]:
        """Load all trash talk responses (tiers 1-5) for character"""
        cache = {1: [], 2: [], 3: [], 4: [], 5: []}

        responses = self.db.get_responses_by_character(self.character_id)

        for response in responses:
            tier = response['tier']
            if tier >= 1:  # Only positive tiers (trash talk)
                cache[tier].append(response)

        print(f"Loaded {sum(len(v) for v in cache.values())} trash talk responses")
        return cache

    def _load_grunt_cache(self) -> Dict[str, List[Dict]]:
        """Load all grunt sounds (negative tiers) for character"""
        cache = {'light': [], 'medium': [], 'heavy': []}

        responses = self.db.get_responses_by_character(self.character_id)

        for response in responses:
            tier = response['tier']
            if tier == -1:
                cache['light'].append(response)
            elif tier == -2:
                cache['medium'].append(response)
            elif tier == -3:
                cache['heavy'].append(response)

        total_grunts = sum(len(v) for v in cache.values())
        print(f"Loaded {total_grunts} grunt sounds")

        if total_grunts == 0:
            print("⚠️  Warning: This character has no grunt sounds (created before grunt feature)")
            print("   Fallback: Voice grunts mode will work silently, use hit_sounds or silent mode instead")
            print("   Or recreate the character to get grunt sounds")

        return cache

    def handle_punch(self, force_value: float, max_force: float = 1023.0, is_initial: bool = False, is_final: bool = False) -> Dict:
        """
        Main handler called when accelerometer detects a punch.

        Flow:
        1. Play grunt immediately (if enabled)
        2. Add punch to combo
        3. Start/reset combo timer
        4. When combo ends (after timeout), play trash talk

        Args:
            force_value: Raw force reading from accelerometer (0-1023)
            max_force: Maximum force value for normalization
            is_initial: True if this is the immediate "start" of the hit (for sound)
            is_final: True if this is the final "end" of the hit (for stats)

        Returns:
            Dict with response details including grunt and whether combo ended
        """
        start_time = time.time()

        # Normalize force to percentage
        force_pct = (force_value / max_force) * 100

        # Determine tier (1-5)
        tier = self._calculate_tier(force_pct)

        # Play immediate feedback based on mode (if force > 20%)
        feedback_played = None
        
        # --- Logic for Audio Playback ---
        # Play sound if:
        # 1. It's an "initial" event (immediate trigger) - ALWAYS play, ignore force threshold (assume valid hit)
        # 2. It's a legacy event (no flags) AND force > 20%
        # 3. Don't play sound on "final" event (to avoid double sound), unless we want a "heavy" correction?
        #    For now, suppress final sound to ensure 1 punch = 1 sound.
        
        should_play_sound = False
        if is_initial:
            should_play_sound = True
        elif is_final:
            should_play_sound = False
        else:
            # Legacy / Standard logic
            if force_pct >= 20:
                should_play_sound = True

        if should_play_sound:
            if self.feedback_mode == 'grunts':
                # Play character voice grunt
                grunt = self._select_grunt(force_pct)
                if grunt:
                    self._play_audio(grunt['audio_path'])
                    feedback_played = grunt['text']

            elif self.feedback_mode == 'hit_sounds':
                # Play cinematic hit sound
                hit_sound = self.hit_sound_player.get_sound(force_pct)
                if hit_sound:
                    self._play_audio(hit_sound)
                    feedback_played = f"HIT ({force_pct:.0f}%)"

        # --- Logic for Combo & Stats (Only on FINAL or Legacy) ---
        # We don't want to log "initial" events as punches because force is inaccurate (100.0 placeholder)
        if is_initial:
            return {
                "force": force_pct,
                "tier": tier,
                "feedback": feedback_played,
                "is_initial": True
            }

        # Standard processing for final/legacy events
        
        # Add to combo
        self.combo_punches.append({
            'force': force_pct,
            'tier': tier,
            'timestamp': time.time()
        })

        # Cancel previous combo timer
        if self.combo_timer:
            self.combo_timer.cancel()

        # Start new combo timer
        self.combo_timer = threading.Timer(self.combo_timeout, self._end_combo)
        self.combo_timer.start()

        # Calculate latency
        latency_ms = int((time.time() - start_time) * 1000)

        # Log punch
        self.db.log_punch(
            session_id=self.session_id,
            character_id=self.character_id,
            force_value=force_pct,
            tier=tier,
            response_id=None,  # Will be set when combo ends
            latency_ms=latency_ms
        )

        return {
            "force": force_pct,
            "tier": tier,
            "text": feedback_played or "",  # For compatibility with old frontend code
            "feedback": feedback_played,
            "feedback_mode": self.feedback_mode,
            "combo_count": len(self.combo_punches),
            "latency_ms": latency_ms,
            "timestamp": time.time()
        }

    def _end_combo(self):
        """Called when combo timer expires - play trash talk based on combo"""
        if not self.combo_punches:
            return

        # Calculate combo stats
        avg_force = sum(p['force'] for p in self.combo_punches) / len(self.combo_punches)
        max_force = max(p['force'] for p in self.combo_punches)
        combo_length = len(self.combo_punches)

        # Determine tier based on best punch in combo
        tier = self._calculate_tier(max_force)

        # Select and play trash talk
        response = self._select_response(tier)
        if response:
            self._play_audio(response['audio_path'])

            print(f"Combo ended: {combo_length} punches, avg {avg_force:.1f}%, max {max_force:.1f}%")
            print(f"  → \"{response['text']}\"")

        # Clear combo
        self.combo_punches.clear()
        self.combo_timer = None

    def _calculate_tier(self, force_pct: float) -> int:
        """
        Map force percentage to tier (1-5)

        Tier 1: 0-20% (Weak)
        Tier 2: 20-40% (Light)
        Tier 3: 40-60% (Medium)
        Tier 4: 60-85% (Hard)
        Tier 5: 85-100% (Maximum)
        """
        if force_pct < 20:
            return 1
        elif force_pct < 40:
            return 2
        elif force_pct < 60:
            return 3
        elif force_pct < 85:
            return 4
        else:
            return 5

    def _select_grunt(self, force_pct: float) -> Optional[Dict]:
        """
        Select appropriate grunt based on punch force

        light: 20-50%
        medium: 50-75%
        heavy: 75%+

        Returns None if character doesn't have grunt sounds (old characters)
        """
        if force_pct < 50:
            level = 'light'
        elif force_pct < 75:
            level = 'medium'
        else:
            level = 'heavy'

        candidates = self.grunt_cache.get(level, [])
        if not candidates:
            # Old character without grunts - fallback gracefully
            return None

        return random.choice(candidates)

    def _select_response(self, tier: int) -> Optional[Dict]:
        """
        Select appropriate response for tier, avoiding recent repeats.

        Returns random response from tier, excluding recently played ones.
        """
        candidates = self.response_cache.get(tier, [])

        if not candidates:
            return None

        # Filter out recently used responses
        available = [r for r in candidates if r['id'] not in self.recent_responses]

        # If all used recently, reset and use all
        if not available:
            available = candidates
            self.recent_responses.clear()

        # Select random response
        response = random.choice(available)

        # Track usage
        self.recent_responses.append(response['id'])
        if len(self.recent_responses) > self.max_recent:
            self.recent_responses.pop(0)

        return response

    def _play_audio(self, audio_path: str):
        """
        Play audio file. 
        Tries to use preloaded pygame sound (instant).
        Falls back to mpg123 subprocess if pygame not available.
        """
        # 1. Try Pygame (Memory playback - Fastest)
        if PYGAME_AVAILABLE and audio_path in self.sound_assets:
            try:
                # Stop currently playing sounds on this channel? 
                # For now just play (mixing is fine, or maybe we want to cut off previous grunt?)
                # Generally for punches, overlapping sounds is okay or even better.
                # For trash talk, maybe we want to ensure clarity?
                self.sound_assets[audio_path].play()
                return
            except Exception as e:
                print(f"⚠️  Pygame playback error: {e}")

        # 2. Fallback to mpg123 (Disk playback - Low Latency)
        with self.audio_lock:
            # Stop current audio if playing
            if self.current_process:
                try:
                    self.current_process.terminate()
                except:
                    pass

            try:
                self.current_process = subprocess.Popen(
                    ['mpg123', '-q', audio_path],  # -q for quiet (no output)
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
            except FileNotFoundError:
                print(f"mpg123 not found. Install with: sudo apt-get install mpg123")
                print(f"Would play: {audio_path}")

    def set_feedback_mode(self, mode: str):
        """
        Change feedback mode dynamically during workout

        Args:
            mode: 'grunts', 'hit_sounds', or 'silent'
        """
        print(f"🔄 Changing feedback mode: {self.feedback_mode} → {mode}")
        self.feedback_mode = mode

        # Initialize hit sound player if switching to hit_sounds
        if mode == 'hit_sounds':
            if not self.hit_sound_player:
                self.hit_sound_player = HitSoundPlayer(self.data_dir)
                print(f"   Loaded hit sound player")
                # Preload them now
                self._preload_hit_sounds()

    def stop_audio(self):
        """Stop current audio playback"""
        # Stop Pygame
        if PYGAME_AVAILABLE:
            pygame.mixer.stop()

        # Stop subprocess
        with self.audio_lock:
            if self.current_process:
                try:
                    self.current_process.terminate()
                    self.current_process = None
                except:
                    pass


class MockSensorSimulator:
    """Simulates punch sensor for testing without hardware"""

    def __init__(self, punch_handler: PunchHandler):
        self.handler = punch_handler
        self.max_force = 1023.0

    def simulate_workout(self, num_punches: int = 20):
        """Simulate a workout session with random punch strengths"""
        print(f"\n=== Starting simulated workout ({num_punches} punches) ===\n")

        for i in range(num_punches):
            # Random force (weighted toward medium punches)
            force = random.triangular(0, self.max_force, self.max_force * 0.5)

            print(f"Punch {i+1}/{num_punches}: Force = {force:.0f}")

            result = self.handler.handle_punch(force, self.max_force)

            print(f"  → Tier {result['tier']}: \"{result['text']}\"")
            print(f"  → Latency: {result['latency_ms']}ms\n")

            # Wait between punches (realistic timing)
            time.sleep(random.uniform(1.5, 3.0))

        print("=== Workout complete ===")


def test_punch_handler():
    """Test punch handling with mock data"""
    from dotenv import load_dotenv
    load_dotenv()

    db = Database('../data/punching_bag.db')

    # Get first character
    characters = db.get_all_characters()
    if not characters:
        print("No characters found. Run character_generator.py first.")
        return

    character = characters[0]
    print(f"Using character: {character['name']}")

    # Create session
    session_id = db.create_session(character['id'])
    print(f"Session ID: {session_id}")

    # Initialize handler
    handler = PunchHandler(db, character['id'], session_id)

    # Simulate workout
    simulator = MockSensorSimulator(handler)
    simulator.simulate_workout(num_punches=10)

    # End session
    db.end_session(session_id)

    # Show stats
    stats = db.get_character_stats(character['id'])
    print(f"\n=== Character Stats ===")
    print(f"Total sessions: {stats['total_sessions']}")
    print(f"Total punches: {stats['total_punches']}")
    print(f"Avg force: {stats['avg_force']:.1f}%")
    print(f"Max force: {stats['max_force']:.1f}%")


if __name__ == '__main__':
    test_punch_handler()
