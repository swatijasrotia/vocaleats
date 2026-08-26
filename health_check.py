#!/usr/bin/env python3
"""
Health check script for Railway deployment
"""
import requests
import time
import sys
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def check_clover_oauth():
    """Check if Clover OAuth Flask app is running"""
    try:
        # Try to connect to the Flask app on port 5001
        response = requests.get('http://localhost:5001/health', timeout=5)
        if response.status_code == 200:
            logger.info("Clover OAuth Flask app is healthy")
            return True
        else:
            logger.error(f"Clover OAuth Flask app returned status {response.status_code}")
            return False
    except requests.exceptions.RequestException as e:
        logger.error(f"Clover OAuth Flask app health check failed: {e}")
        return False

def main():
    """Main health check function"""
    logger.info("Performing health checks...")
    
    # Check Clover OAuth Flask app
    oauth_healthy = check_clover_oauth()
    
    # For now, we'll consider the service healthy if at least the OAuth app is running
    # The voice agent doesn't expose a health endpoint, so we can't check it easily
    if oauth_healthy:
        logger.info("Health check passed - Clover OAuth app is running")
        sys.exit(0)
    else:
        logger.error("Health check failed - Clover OAuth app is not responding")
        sys.exit(1)

if __name__ == "__main__":
    main() 