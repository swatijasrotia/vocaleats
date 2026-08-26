#!/usr/bin/env python3
"""
Script to download required models for production deployment.
Run this before starting the main application.
"""

import subprocess
import sys
import os

def download_models():
    """Download required models for the voice assistant."""
    print("Downloading required models...")
    
    try:
        # Download turn detector models
        print("Downloading turn detector models...")
        result = subprocess.run([
            sys.executable, "main.py", "download-files"
        ], capture_output=True, text=True, cwd=os.path.dirname(__file__))
        
        if result.returncode == 0:
            print("✅ Models downloaded successfully!")
            print(result.stdout)
        else:
            print("❌ Error downloading models:")
            print(result.stderr)
            return False
            
    except Exception as e:
        print(f"❌ Exception during model download: {e}")
        return False
    
    return True

if __name__ == "__main__":
    success = download_models()
    sys.exit(0 if success else 1) 