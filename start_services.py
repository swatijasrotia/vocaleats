#!/usr/bin/env python3
"""
Startup script to run both the voice agent and Clover OAuth Flask app
"""
import subprocess
import sys
import os
import signal
import time
from multiprocessing import Process
import logging

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

def run_voice_agent():
    """Run the main voice agent application"""
    try:
        logger.info("Starting voice agent application...")
        subprocess.run([sys.executable, "main.py", "start"], check=True)
    except subprocess.CalledProcessError as e:
        logger.error(f"Voice agent failed to start: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        logger.info("Voice agent stopped by user")
    except Exception as e:
        logger.error(f"Unexpected error in voice agent: {e}")
        sys.exit(1)

def run_clover_oauth():
    """Run the Clover OAuth Flask application"""
    try:
        logger.info("Starting Clover OAuth Flask application...")
        # Use Railway's PORT environment variable or fallback to 8080 for development
        os.environ['FLASK_PORT'] = os.getenv('PORT', '5001')
        subprocess.run([sys.executable, "clover_oauth_app.py"], check=True)
    except subprocess.CalledProcessError as e:
        logger.error(f"Clover OAuth app failed to start: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        logger.info("Clover OAuth app stopped by user")
    except Exception as e:
        logger.error(f"Unexpected error in Clover OAuth app: {e}")
        sys.exit(1)

def signal_handler(signum, frame):
    """Handle shutdown signals"""
    logger.info(f"Received signal {signum}, shutting down...")
    sys.exit(0)

def main():
    """Main function to start both services"""
    logger.info("=" * 60)
    logger.info("STARTING VOICE AGENT + CLOVER OAUTH SERVICES")
    logger.info("=" * 60)
    
    # Set up signal handlers
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    
    # First, download models if needed
    logger.info("Downloading models...")
    try:
        subprocess.run([sys.executable, "download_models.py"], check=True)
        logger.info("Models downloaded successfully")
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to download models: {e}")
        sys.exit(1)
    
    # Start both services in separate processes
    voice_process = Process(target=run_voice_agent, name="VoiceAgent")
    oauth_process = Process(target=run_clover_oauth, name="CloverOAuth")
    
    try:
        logger.info("Starting Clover OAuth process...")
        oauth_process.start()
        time.sleep(2)  # Give Flask a moment to start
        
        logger.info("Starting voice agent process...")
        voice_process.start()
        time.sleep(2)  # Give voice agent a moment to start
        
        logger.info("Both services started successfully!")
        logger.info("Clover OAuth: Running on http://127.0.0.1:5001")
        logger.info("Voice Agent: Running on LiveKit")
        logger.info("=" * 60)
        logger.info("Press Ctrl+C to stop all services")
        logger.info("=" * 60)
        
        # Wait for both processes
        voice_process.join()
        oauth_process.join()
        
    except KeyboardInterrupt:
        logger.info("Received interrupt signal, shutting down...")
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
    finally:
        # Clean up processes
        if voice_process.is_alive():
            logger.info("Terminating voice agent process...")
            voice_process.terminate()
            voice_process.join(timeout=5)
            if voice_process.is_alive():
                voice_process.kill()
        
        if oauth_process.is_alive():
            logger.info("Terminating Clover OAuth process...")
            oauth_process.terminate()
            oauth_process.join(timeout=5)
            if oauth_process.is_alive():
                oauth_process.kill()
        
        logger.info("All services stopped")

if __name__ == "__main__":
    main() 