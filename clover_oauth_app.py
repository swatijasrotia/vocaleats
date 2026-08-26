from flask import Flask, render_template, request, redirect, url_for, jsonify
from flask_cors import CORS
import requests
import os
import logging
from dotenv import load_dotenv

from datetime import datetime, timezone
from urllib.parse import urlencode
from config.database import DatabaseConfig
import time

# Load environment variables from .env file
load_dotenv()

# Configure logging with environment variable control
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
log_level = getattr(logging, LOG_LEVEL, logging.INFO)

logging.basicConfig(
    level=log_level,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('clover_oauth.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)
logger.info(f"Logging level set to: {LOG_LEVEL}")

# Clover OAuth Configuration
CLOVER_CLIENT_ID = os.getenv("CLOVER_CLIENT_ID")
CLOVER_CLIENT_SECRET = os.getenv("CLOVER_CLIENT_SECRET")
CLOVER_TOKEN_URL = os.getenv("CLOVER_TOKEN_URL")
CLOVER_REFRESH_URL = os.getenv("CLOVER_REFRESH_URL")
CLOVER_BASE_URL = os.getenv("CLOVER_BASE_URL")

# Log environment variable loading
logger.info("Loading Clover OAuth configuration from environment variables...")
logger.info(f"CLOVER_CLIENT_ID: {'*' * len(CLOVER_CLIENT_ID) if CLOVER_CLIENT_ID else 'Not set'}")
logger.info(f"CLOVER_CLIENT_SECRET: {'*' * len(CLOVER_CLIENT_SECRET) if CLOVER_CLIENT_SECRET else 'Not set'}")
logger.info(f"CLOVER_TOKEN_URL: {CLOVER_TOKEN_URL}")
logger.info(f"CLOVER_REFRESH_URL: {CLOVER_REFRESH_URL}")


app = Flask(__name__)

# Configure CORS for development and production
# Only consider it production if RAILWAY_ENVIRONMENT is set (not just PORT)
is_production = os.getenv("RAILWAY_ENVIRONMENT") is not None
if is_production:
    # Production CORS - more restrictive
    CORS(app, 
         origins=["https://vocaleats.com", "https://www.vocaleats.com"],
         methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
         allow_headers=["Content-Type", "Authorization", "Accept"],
         supports_credentials=True)
else:
    # Development CORS - allow localhost, 127.0.0.1, and 0.0.0.0 with various ports
    CORS(app, 
         origins=[
             "http://localhost:3000", "http://127.0.0.1:3000", "http://0.0.0.0:3000",
             "http://localhost:5000", "http://127.0.0.1:5000", "http://0.0.0.0:5000",
             "http://localhost:5001", "http://127.0.0.1:5001", "http://0.0.0.0:5001"
         ],
         methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
         allow_headers=["Content-Type", "Authorization", "Accept"],
         supports_credentials=True)
    logger.info("CORS configured for development - allowing localhost origins")

# Initialize database configuration
db_config = DatabaseConfig()

def get_clover_headers(access_token=None, merchant_id=None):
    """Get Clover API headers with access token"""
    if access_token:
        return {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json"
        }
    elif merchant_id:
        # Try to get access token from database
        token_data = db_config.get_oauth_tokens_by_merchant_id(merchant_id)
        if token_data and token_data.get('access_token'):
            return {
                "Authorization": f"Bearer {token_data['access_token']}",
                "Accept": "application/json",
                "Content-Type": "application/json"
            }



def get_merchant_id_and_token(provided_merchant_id: str = None):
    """
    Get merchant ID and access token from database.
    
    Args:
        provided_merchant_id (str): Optional merchant ID. If provided, fetches token for this specific merchant.
                                   If not provided, falls back to the first available merchant.
    
    Returns:
        Tuple of (merchant_id, access_token) or (None, None) if not found
    """
    try:
        if not db_config.supabase_client:
            logger.error("Database client not initialized")
            return None, None
        
        if provided_merchant_id:
            # Use the provided merchant_id to fetch the specific merchant's token
            logger.info(f"Fetching token for specific merchant_id: {provided_merchant_id}")
            response = db_config.supabase_client.table("restaurants").select(
                "merchant_id, access_token"
            ).eq("merchant_id", provided_merchant_id).execute()
            
            if response.data:
                merchant_data = response.data[0]
                merchant_id = merchant_data.get('merchant_id')
                access_token = merchant_data.get('access_token')
                logger.info(f"Retrieved token for merchant_id: {merchant_id}")
                return merchant_id, access_token
            else:
                logger.warning(f"No restaurant found for merchant_id: {provided_merchant_id}")
                return None, None
        else:
            # Fallback: Get the first available merchant from the database
            logger.info("No merchant_id provided, using first available merchant")
            response = db_config.supabase_client.table("restaurants").select(
                "merchant_id, access_token"
            ).not_.is_("access_token", "null").limit(1).execute()
            
            if response.data:
                merchant_data = response.data[0]
                merchant_id = merchant_data.get('merchant_id')
                access_token = merchant_data.get('access_token')
                logger.info(f"Retrieved merchant_id: {merchant_id} and access_token from database")
                return merchant_id, access_token
            else:
                logger.warning("No restaurants with OAuth tokens found in database")
                return None, None
            
    except Exception as e:
        logger.error(f"Error getting merchant_id and access_token from database: {e}")
        return None, None


def is_token_expired(expiration_timestamp, buffer_minutes=5):
    """
    Check if a token is expired or will expire soon.
    
    Args:
        expiration_timestamp (int): Token expiration time in seconds since epoch
        buffer_minutes (int): Consider token expired if it expires within this many minutes
        
    Returns:
        bool: True if token is expired or will expire soon
    """
    if not expiration_timestamp:
        logger.warning("No expiration timestamp provided, considering token expired")
        return True
    
    try:
        # Current time in seconds since epoch
        current_time = int(time.time())
        
        # Add buffer (5 minutes by default)
        buffer_seconds = buffer_minutes * 60
        
        # Check if token expires within buffer time
        is_expired = (expiration_timestamp - current_time) <= buffer_seconds
        
        if is_expired:
            remaining_time = expiration_timestamp - current_time
            logger.info(f"Token expires in {remaining_time} seconds (within {buffer_minutes} minute buffer)")
        
        return is_expired
        
    except Exception as e:
        logger.error(f"Error checking token expiration: {e}")
        return True  # Assume expired on error


def refresh_access_token(merchant_id, refresh_token):
    """
    Refresh the access token using the refresh token.
    
    Args:
        merchant_id (str): The merchant ID
        refresh_token (str): The refresh token
        
    Returns:
        dict: Result containing success status and token data or error
    """
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== REFRESHING ACCESS TOKEN =====")
    logger.info(f"[{request_id}] Merchant ID: {merchant_id}")
    
    try:
        # Prepare refresh request data
        refresh_data = {
            'client_id': CLOVER_CLIENT_ID,
            'refresh_token': refresh_token
        }
        
        headers = {
            'Content-Type': 'application/json'
        }
        
        logger.info(f"[{request_id}] Making refresh request to: {CLOVER_REFRESH_URL}")
        
        # Make POST request to Clover refresh endpoint
        response = requests.post(CLOVER_REFRESH_URL, json=refresh_data, headers=headers, timeout=10)
        
        logger.info(f"[{request_id}] Refresh response status: {response.status_code}")
        
        if response.status_code == 200:
            token_data = response.json()
            logger.info(f"[{request_id}] Token refresh successful!")
            logger.info(f"[{request_id}] New token data keys: {list(token_data.keys())}")
            
            # Update tokens in database
            update_result = update_tokens_in_database(merchant_id, token_data, request_id)
            
            if update_result['success']:
                logger.info(f"[{request_id}] Database updated successfully")
                logger.info(f"[{request_id}] ===== TOKEN REFRESH COMPLETED SUCCESSFULLY =====")
                return {
                    'success': True,
                    'access_token': token_data.get('access_token'),
                    'refresh_token': token_data.get('refresh_token'),
                    'access_token_expiration': token_data.get('access_token_expiration'),
                    'refresh_token_expiration': token_data.get('refresh_token_expiration')
                }
            else:
                logger.error(f"[{request_id}] Failed to update database: {update_result.get('error')}")
                return {
                    'success': False,
                    'error': f"Token refreshed but database update failed: {update_result.get('error')}"
                }
        
        elif response.status_code == 401:
            error_msg = "Refresh token is invalid or expired. Re-authentication required."
            logger.error(f"[{request_id}] {error_msg}")
            logger.info(f"[{request_id}] ===== TOKEN REFRESH FAILED - REAUTH REQUIRED =====")
            return {
                'success': False,
                'error': error_msg,
                'requires_reauth': True
            }
        
        else:
            error_msg = f"Token refresh failed: {response.status_code} - {response.text}"
            logger.error(f"[{request_id}] {error_msg}")
            logger.info(f"[{request_id}] ===== TOKEN REFRESH FAILED =====")
            return {
                'success': False,
                'error': error_msg
            }
            
    except requests.RequestException as e:
        error_msg = f"Network error during token refresh: {str(e)}"
        logger.error(f"[{request_id}] {error_msg}")
        logger.info(f"[{request_id}] ===== TOKEN REFRESH FAILED WITH NETWORK ERROR =====")
        return {
            'success': False,
            'error': error_msg
        }
    except Exception as e:
        error_msg = f"Unexpected error during token refresh: {str(e)}"
        logger.error(f"[{request_id}] {error_msg}")
        logger.info(f"[{request_id}] ===== TOKEN REFRESH FAILED WITH EXCEPTION =====")
        return {
            'success': False,
            'error': error_msg
        }


def update_tokens_in_database(merchant_id, token_data, request_id):
    """
    Update tokens in the database after successful refresh.
    
    Args:
        merchant_id (str): The merchant ID
        token_data (dict): Token data from Clover API
        request_id (str): Request ID for logging
        
    Returns:
        dict: Result containing success status and error if any
    """
    try:
        update_data = {
            'access_token': token_data.get('access_token'),
            'refresh_token': token_data.get('refresh_token'),
            'access_token_expiration': token_data.get('access_token_expiration'),
            'refresh_token_expiration': token_data.get('refresh_token_expiration'),
            'token_updated_at': datetime.now(timezone.utc).isoformat()
        }
        
        # Remove None values
        update_data = {k: v for k, v in update_data.items() if v is not None}
        
        logger.info(f"[{request_id}] Updating database with new tokens for merchant: {merchant_id}")
        
        # Update the restaurant record
        response = db_config.supabase_client.table("restaurants").update(update_data).eq("merchant_id", merchant_id).execute()
        
        if response.data:
            logger.info(f"[{request_id}] Database update successful")
            return {
                'success': True,
                'data': response.data[0]
            }
        else:
            logger.error(f"[{request_id}] No data returned from database update")
            return {
                'success': False,
                'error': 'No data returned from database update'
            }
            
    except Exception as e:
        error_msg = f"Error updating tokens in database: {str(e)}"
        logger.error(f"[{request_id}] {error_msg}")
        return {
            'success': False,
            'error': error_msg
        }


def get_valid_token(merchant_id):
    """
    Get a valid access token, refreshing if necessary.
    
    Args:
        merchant_id (str): The merchant ID
        
    Returns:
        dict: Result containing success status and access token or error
    """
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.debug(f"[{request_id}] Getting valid token for merchant: {merchant_id}")
    
    try:
        # Get current token data from database
        token_data = db_config.get_oauth_tokens_by_merchant_id(merchant_id)
        
        if not token_data:
            logger.error(f"[{request_id}] No token data found for merchant: {merchant_id}")
            return {
                'success': False,
                'error': 'No token data found for merchant',
                'requires_reauth': True
            }
        
        access_token = token_data.get('access_token')
        refresh_token = token_data.get('refresh_token')
        access_token_expiration = token_data.get('access_token_expiration')
        
        if not access_token:
            logger.error(f"[{request_id}] No access token found for merchant: {merchant_id}")
            return {
                'success': False,
                'error': 'No access token found',
                'requires_reauth': True
            }
        
        # Check if access token is expired or will expire soon
        if not is_token_expired(access_token_expiration):
            logger.debug(f"[{request_id}] Access token is still valid")
            return {
                'success': True,
                'access_token': access_token
            }
        
        # Access token is expired, try to refresh
        logger.info(f"[{request_id}] Access token is expired, attempting refresh")
        
        if not refresh_token:
            logger.error(f"[{request_id}] No refresh token available for merchant: {merchant_id}")
            return {
                'success': False,
                'error': 'No refresh token available',
                'requires_reauth': True
            }
        
        # Attempt to refresh the token
        refresh_result = refresh_access_token(merchant_id, refresh_token)
        
        if refresh_result['success']:
            logger.info(f"[{request_id}] Token refresh successful")
            return {
                'success': True,
                'access_token': refresh_result['access_token']
            }
        else:
            logger.error(f"[{request_id}] Token refresh failed: {refresh_result.get('error')}")
            return refresh_result
            
    except Exception as e:
        error_msg = f"Error getting valid token: {str(e)}"
        logger.error(f"[{request_id}] {error_msg}")
        return {
            'success': False,
            'error': error_msg
        }


def make_clover_api_request(url, method='GET', data=None, merchant_id=None):
    """
    Make a request to Clover API with automatic token refresh on 401 errors.
    
    Args:
        url (str): The API endpoint URL
        method (str): HTTP method (GET, POST, etc.)
        data (dict): Request data for POST requests
        merchant_id (str): Merchant ID for token lookup
        
    Returns:
        requests.Response: The response object
    """
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    
    # Get valid token
    token_result = get_valid_token(merchant_id)
    
    if not token_result['success']:
        logger.error(f"[{request_id}] Could not get valid token: {token_result.get('error')}")
        # Create a mock response for consistent error handling
        mock_response = requests.Response()
        mock_response.status_code = 401
        mock_response._content = f'{{"error": "{token_result.get("error")}"}}'.encode()
        return mock_response
    
    access_token = token_result['access_token']
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json"
    }
    
    try:
        logger.debug(f"[{request_id}] Making {method} request to: {url}")
        
        if method.upper() == 'GET':
            response = requests.get(url, headers=headers, timeout=10)
        elif method.upper() == 'POST':
            response = requests.post(url, json=data, headers=headers, timeout=10)
        else:
            response = requests.request(method, url, json=data, headers=headers, timeout=10)
        
        logger.debug(f"[{request_id}] Response status: {response.status_code}")
        
        # If we get a 401, try to refresh token once and retry
        if response.status_code == 401:
            logger.warning(f"[{request_id}] Got 401 error, attempting token refresh and retry")
            
            # Try to refresh token
            token_result = get_valid_token(merchant_id)
            
            if token_result['success']:
                # Update headers with new token
                headers["Authorization"] = f"Bearer {token_result['access_token']}"
                
                logger.info(f"[{request_id}] Retrying request with refreshed token")
                
                # Retry the request
                if method.upper() == 'GET':
                    response = requests.get(url, headers=headers, timeout=10)
                elif method.upper() == 'POST':
                    response = requests.post(url, json=data, headers=headers, timeout=10)
                else:
                    response = requests.request(method, url, json=data, headers=headers, timeout=10)
                
                logger.info(f"[{request_id}] Retry response status: {response.status_code}")
            else:
                logger.error(f"[{request_id}] Token refresh failed, cannot retry request")
        
        return response
        
    except requests.RequestException as e:
        logger.error(f"[{request_id}] Request failed: {str(e)}")
        # Create a mock response for consistent error handling
        mock_response = requests.Response()
        mock_response.status_code = 500
        mock_response._content = f'{{"error": "Request failed: {str(e)}"}}'.encode()
        return mock_response


@app.route('/exchange_token', methods=['POST'])
def exchange_token():
    """Exchange authorization code for access token"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    merchant_id = None
    logger.info(f"[{request_id}] ===== EXCHANGE_TOKEN REQUEST STARTED =====")
    
    try:
        # Log request details
        logger.info(f"[{request_id}] Request Method: {request.method}")
        logger.info(f"[{request_id}] Request Headers: {dict(request.headers)}")
        logger.info(f"[{request_id}] Request Content-Type: {request.content_type}")
        logger.info(f"[{request_id}] Request is JSON: {request.is_json}")
        
        # Handle both form data and JSON requests
        if request.is_json:
            data = request.get_json()
            logger.info(f"[{request_id}] Received JSON data: {data}")
            code = data.get('code')
            merchant_id = data.get('merchant_id')
            employee_id = data.get('employee_id')
            client_id = data.get('client_id')
        else:
            form_data = dict(request.form)
            logger.info(f"[{request_id}] Received form data: {form_data}")
            code = request.form.get('code')
            merchant_id = request.form.get('merchant_id')
            employee_id = request.form.get('employee_id')
            client_id = request.form.get('client_id')
        
        # Log extracted parameters
        logger.info(f"[{request_id}] Extracted parameters:")
        logger.info(f"[{request_id}]   - code: {code[:10] + '...' if code and len(code) > 10 else code}")
        logger.info(f"[{request_id}]   - merchant_id: {merchant_id}")
        logger.info(f"[{request_id}]   - employee_id: {employee_id}")
        logger.info(f"[{request_id}]   - client_id: {client_id}")
        
        if not code:
            logger.error(f"[{request_id}] ERROR: No authorization code provided")
            return jsonify({'error': 'No authorization code provided'}), 400
        
        # Prepare token exchange request
        token_data = {
            'client_id': CLOVER_CLIENT_ID,
            'client_secret': CLOVER_CLIENT_SECRET,
            'code': code
        }
        
        logger.info(f"[{request_id}] Preparing Clover token exchange request:")
        logger.info(f"[{request_id}]   - Clover Token URL: {CLOVER_TOKEN_URL}")
        logger.info(f"[{request_id}]   - Client ID: {CLOVER_CLIENT_ID}")
        logger.info(f"[{request_id}]   - Client Secret: {CLOVER_CLIENT_SECRET[:10] + '...' if CLOVER_CLIENT_SECRET else 'None'}")
        logger.info(f"[{request_id}]   - Authorization Code: {code[:10] + '...' if code and len(code) > 10 else code}")
        
        # Make POST request to Clover token endpoint with JSON content type
        headers = {
            'Content-Type': 'application/json'
        }
        
        logger.info(f"[{request_id}] Making request to Clover API...")
        logger.info(f"[{request_id}] Request Headers: {headers}")
        
        response = requests.post(CLOVER_TOKEN_URL, json=token_data, headers=headers)
        
        logger.info(f"[{request_id}] Clover API Response received:")
        logger.info(f"[{request_id}]   - Status Code: {response.status_code}")
       
        if response.status_code == 200:
            token_response = response.json()
            logger.info(f"[{request_id}] SUCCESS: Token exchange successful!")
            logger.info(f"[{request_id}] Token response keys: {list(token_response.keys())}")
            
           
             
            # Fetch merchant details using the access token and merchant_id
            access_token = token_response.get('access_token')
            logger.info(f"[{request_id}] Access token: {access_token}")
            logger.info(f"[{request_id}] Merchant ID from request: {merchant_id}")
            
            if access_token and merchant_id:
                logger.info(f"[{request_id}] Fetching merchant details after successful token exchange")
                merchant_result = fetch_merchant_details(access_token, merchant_id, token_response)
                
                if merchant_result['success']:
                    logger.info(f"[{request_id}] Merchant details fetched successfully")
                    merchant_info = merchant_result['merchant']
                    logger.info(f"[{request_id}] Merchant details: {merchant_info}")
                    
                    # Log database result
                    if 'database_result' in merchant_result:
                        db_result = merchant_result['database_result']
                        if db_result['success']:
                            logger.info(f"[{request_id}] Database operation successful: {db_result.get('message')}")
                        else:
                            logger.warning(f"[{request_id}] Database operation failed: {db_result.get('error')}")
                else:
                    logger.warning(f"[{request_id}] Failed to fetch merchant details: {merchant_result.get('error')}")
                    merchant_info = None
            else:
                logger.warning(f"[{request_id}] Missing access_token or merchant_id, skipping merchant details fetch")
                merchant_info = None
            
            # If this is a JSON request, return JSON response
            if request.is_json:
                response_data = {
                    'success': True,
                    'access_token': token_response.get('access_token'),
                    'refresh_token': token_response.get('refresh_token'),
                    'merchant_id': merchant_id,
                    'access_token_expiration': token_response.get('access_token_expiration'),
                    'refresh_token_expiration': token_response.get('refresh_token_expiration'),
                    'merchant_details': merchant_info
                }
                logger.info(f"[{request_id}] Returning JSON response to client with merchant details")
                logger.info(f"[{request_id}] ===== EXCHANGE_TOKEN REQUEST COMPLETED SUCCESSFULLY =====")
                return jsonify(response_data)
            else:
                # Return HTML template for form-based requests
                logger.info(f"[{request_id}] Returning HTML template response to client")
                logger.info(f"[{request_id}] ===== EXCHANGE_TOKEN REQUEST COMPLETED SUCCESSFULLY =====")
                return render_template('tokens.html', tokens=token_response)
        else:
            error_details = f"Token exchange failed: {response.status_code} - {response.text}"
            logger.error(f"[{request_id}] ERROR: Token exchange failed!")
            logger.error(f"[{request_id}] Error details: {error_details}")
            logger.error(f"[{request_id}] Request URL: {CLOVER_TOKEN_URL}")
            logger.error(f"[{request_id}] Request Headers: {headers}")
            logger.error(f"[{request_id}] Request Data: {token_data}")
            logger.error(f"[{request_id}] Response Status: {response.status_code}")
            logger.error(f"[{request_id}] Response Headers: {dict(response.headers)}")
            logger.error(f"[{request_id}] Response Text: {response.text}")
            
            if request.is_json:
                logger.info(f"[{request_id}] Returning JSON error response to client")
                logger.info(f"[{request_id}] ===== EXCHANGE_TOKEN REQUEST FAILED =====")
                return jsonify({'error': error_details}), 400
            else:
                logger.info(f"[{request_id}] Returning HTML error template to client")
                logger.info(f"[{request_id}] ===== EXCHANGE_TOKEN REQUEST FAILED =====")
                return render_template('error.html', error=error_details)
    
    except Exception as e:
        error_msg = f"Error exchanging token: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")
        logger.error(f"[{request_id}] Exception details: {str(e)}")
        logger.info(f"[{request_id}] ===== EXCHANGE_TOKEN REQUEST FAILED WITH EXCEPTION =====")
        
        if request.is_json:
            return jsonify({'error': error_msg}), 500
        else:
            return render_template('error.html', error=error_msg)

@app.route('/refresh_token', methods=['POST'])
def refresh_token():
    """Refresh access token using refresh token"""
    try:
        refresh_token = request.form.get('refresh_token')
        
        if not refresh_token:
            return jsonify({'error': 'No refresh token provided'}), 400
        
        # Prepare refresh request
        refresh_data = {
            'client_id': CLOVER_CLIENT_ID,
            'refresh_token': refresh_token
        }
        
        # Make POST request to Clover refresh endpoint with JSON content type
        headers = {
            'Content-Type': 'application/json'
        }
        response = requests.post(CLOVER_REFRESH_URL, json=refresh_data, headers=headers)
        
        if response.status_code == 200:
            refresh_response = response.json()
            
            # Note: This function needs merchant_id to update tokens in database
            # For now, we'll return the response without updating database
            # In a real implementation, you'd need to pass merchant_id to this function
            logger.info("Token refresh successful, but not updating database (merchant_id needed)")
            
            return render_template('tokens.html', tokens=refresh_response)
        else:
            error_details = f"Token refresh failed: {response.status_code} - {response.text}"
            print(f"DEBUG - Request URL: {CLOVER_REFRESH_URL}")
            print(f"DEBUG - Request Headers: {headers}")
            print(f"DEBUG - Request Data: {refresh_data}")
            print(f"DEBUG - Response Status: {response.status_code}")
            print(f"DEBUG - Response Headers: {dict(response.headers)}")
            print(f"DEBUG - Response Text: {response.text}")
            
            return render_template('error.html', error=error_details)
    
    except Exception as e:
        return render_template('error.html', error=f"Error refreshing token: {str(e)}")

@app.route('/api_info')
def api_info():
    """Display current API information"""
    return render_template('api_info.html', tokens=tokens)


@app.route('/logs')
def view_logs():
    """View recent logs (for debugging purposes)"""
    try:
        with open('clover_oauth.log', 'r') as f:
            logs = f.readlines()
        # Return last 50 lines
        recent_logs = logs[-50:] if len(logs) > 50 else logs
        return jsonify({
            'log_count': len(logs),
            'recent_logs': recent_logs
        })
    except FileNotFoundError:
        return jsonify({'error': 'Log file not found'}), 404
    except Exception as e:
        return jsonify({'error': f'Error reading logs: {str(e)}'}), 500

@app.route('/health')
def health_check():
    """Health check endpoint"""
    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.now().isoformat(),
        'service': 'Clover OAuth API'
    })

@app.route('/webhooks/clover', methods=['POST'])
def clover_webhook():
    """Handle Clover webhook notifications for app install/uninstall events"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== CLOVER WEBHOOK RECEIVED =====")
    
    try:
        # Log request details
        logger.info(f"[{request_id}] Request Method: {request.method}")
        logger.info(f"[{request_id}] Request Headers: {dict(request.headers)}")
        logger.info(f"[{request_id}] Request Content-Type: {request.content_type}")
        
        # Get the webhook data
        data = request.get_json()
        logger.info(f"[{request_id}] Webhook data received: {data}")
        
        # Handle verification code (initial webhook setup)
        if 'verificationCode' in data:
            verification_code = data['verificationCode']
            logger.info(f"[{request_id}] ===== VERIFICATION CODE RECEIVED =====")
            logger.info(f"[{request_id}] Verification Code: {verification_code}")
            logger.info(f"[{request_id}] Please copy this code and paste it in the Clover Developer Dashboard")
            logger.info(f"[{request_id}] ===== VERIFICATION CODE =====")
            # Return 200 OK to acknowledge receipt
            return jsonify({
                'status': 'verification_received',
                'verificationCode': verification_code,
                'message': 'Please enter this code in the Clover Developer Dashboard to verify the webhook'
            }), 200
        
        # Verify Clover Auth Code header (after initial verification)
        auth_code = request.headers.get('X-Clover-Auth')
        expected_auth_code = os.getenv('CLOVER_AUTH_CODE')
        
        if expected_auth_code:
            if auth_code != expected_auth_code:
                logger.warning(f"[{request_id}] Invalid auth code received: {auth_code}")
                logger.warning(f"[{request_id}] Expected auth code: {expected_auth_code}")
                return jsonify({'error': 'Unauthorized - Invalid auth code'}), 401
            else:
                logger.info(f"[{request_id}] Auth code verified successfully")
        else:
            logger.warning(f"[{request_id}] CLOVER_AUTH_CODE not set in environment - skipping auth verification")
            logger.warning(f"[{request_id}] Please set CLOVER_AUTH_CODE in your .env file after webhook setup")
        
        # Handle webhook events
        app_id = data.get('appId')
        merchants = data.get('merchants', {})
        
        logger.info(f"[{request_id}] Webhook for app ID: {app_id}")
        logger.info(f"[{request_id}] Number of merchants affected: {len(merchants)}")
        
        # Process each merchant's events
        for merchant_id, events in merchants.items():
            logger.info(f"[{request_id}] Processing {len(events)} events for merchant: {merchant_id}")
            
            for event in events:
                event_type = event.get('type')  # CREATE, UPDATE, DELETE
                object_id = event.get('objectId')  # Format: A:<app_id> for app events
                timestamp = event.get('ts')
                
                logger.info(f"[{request_id}] Event details:")
                logger.info(f"[{request_id}]   - Type: {event_type}")
                logger.info(f"[{request_id}]   - Object ID: {object_id}")
                logger.info(f"[{request_id}]   - Timestamp: {timestamp}")
                
                # Check if this is an app event (object_id starts with "A:")
                if object_id and object_id.startswith('A:'):
                    if event_type == 'CREATE':
                        logger.info(f"[{request_id}] ===== APP INSTALLED =====")
                        logger.info(f"[{request_id}] Merchant ID: {merchant_id}")
                        logger.info(f"[{request_id}] App ID: {app_id}")
                        # Handle app installation
                        handle_app_install(merchant_id, app_id, request_id)
                    elif event_type == 'DELETE':
                        logger.info(f"[{request_id}] ===== APP UNINSTALLED =====")
                        logger.info(f"[{request_id}] Merchant ID: {merchant_id}")
                        logger.info(f"[{request_id}] App ID: {app_id}")
                        # Handle app uninstallation
                        handle_app_uninstall(merchant_id, app_id, request_id)
                    elif event_type == 'UPDATE':
                        logger.info(f"[{request_id}] ===== APP UPDATED =====")
                        logger.info(f"[{request_id}] Merchant ID: {merchant_id}")
                        logger.info(f"[{request_id}] App ID: {app_id}")
                        # Handle app update (subscription change, etc.)
                        handle_app_update(merchant_id, app_id, request_id)
                else:
                    logger.info(f"[{request_id}] Non-app event received (object_id: {object_id})")
        
        logger.info(f"[{request_id}] ===== WEBHOOK PROCESSED SUCCESSFULLY =====")
        return jsonify({'status': 'success', 'message': 'Webhook processed successfully'}), 200
        
    except Exception as e:
        error_msg = f"Error processing webhook: {str(e)}"
        logger.error(f"[{request_id}] ERROR: {error_msg}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")
        logger.error(f"[{request_id}] Exception details: {str(e)}")
        logger.info(f"[{request_id}] ===== WEBHOOK PROCESSING FAILED =====")
        return jsonify({'error': error_msg}), 500

def handle_app_install(merchant_id, app_id, request_id):
    """Handle app installation for a merchant"""
    logger.info(f"[{request_id}] Handling app install for merchant: {merchant_id}")
    
    try:
        # Check if restaurant already exists in database
        existing_restaurant = db_config.get_restaurant_by_merchant_id(merchant_id)
        
        if existing_restaurant:
            logger.info(f"[{request_id}] Restaurant already exists for merchant {merchant_id}")
            
            # Update restaurant to mark as active
            if db_config.supabase_client:
                update_data = {
                    'status': 'active',  # Use 'status' column, not 'is_active'
                    'updated_at': datetime.now(timezone.utc).isoformat()
                }
                response = db_config.supabase_client.table("restaurants").update(update_data).eq("merchant_id", merchant_id).execute()
                
                if response.data:
                    logger.info(f"[{request_id}] Restaurant marked as active: {merchant_id}")
                    logger.info(f"[{request_id}] Updated restaurant data: {response.data[0]}")
                else:
                    logger.warning(f"[{request_id}] Failed to update restaurant status")
        else:
            logger.info(f"[{request_id}] New merchant installation - restaurant will be created during OAuth flow")
            # Note: Full restaurant data will be created when merchant completes OAuth flow
            # We could create a placeholder here, but it's better to wait for OAuth completion
        
        logger.info(f"[{request_id}] App install handled successfully for merchant: {merchant_id}")
        
    except Exception as e:
        logger.error(f"[{request_id}] Error handling app install: {str(e)}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")

def handle_app_uninstall(merchant_id, app_id, request_id):
    """Handle app uninstallation for a merchant"""
    logger.info(f"[{request_id}] Handling app uninstall for merchant: {merchant_id}")
    
    try:
        if db_config.supabase_client:
            # Mark restaurant as inactive and clear tokens for security
            update_data = {
                'status': 'inactive',  # Use 'status' column, not 'is_active'
                'access_token': None,  # Clear tokens for security
                'refresh_token': None,
                'updated_at': datetime.now(timezone.utc).isoformat()
            }
            
            response = db_config.supabase_client.table("restaurants").update(update_data).eq("merchant_id", merchant_id).execute()
            
            if response.data:
                logger.info(f"[{request_id}] Restaurant marked as inactive: {merchant_id}")
                logger.info(f"[{request_id}] Tokens cleared for security")
                logger.info(f"[{request_id}] Updated restaurant data: {response.data[0]}")
            else:
                logger.warning(f"[{request_id}] Failed to update restaurant - merchant may not exist in database")
            
            # Optional: Mark subscriptions as cancelled
            logger.info(f"[{request_id}] Checking for active subscriptions to cancel...")
            try:
                subscription_response = db_config.supabase_client.table("subscriptions").update({
                    'status': 'cancelled',
                    'updated_at': datetime.now(timezone.utc).isoformat()
                }).eq("restaurant_id", response.data[0].get('id') if response.data else None).eq("status", "active").execute()
                
                if subscription_response.data:
                    logger.info(f"[{request_id}] Cancelled {len(subscription_response.data)} active subscriptions")
                else:
                    logger.info(f"[{request_id}] No active subscriptions found to cancel")
            except Exception as sub_error:
                logger.warning(f"[{request_id}] Error cancelling subscriptions: {sub_error}")
        else:
            logger.error(f"[{request_id}] Database client not available")
        
        logger.info(f"[{request_id}] App uninstall handled successfully for merchant: {merchant_id}")
        
    except Exception as e:
        logger.error(f"[{request_id}] Error handling app uninstall: {str(e)}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")

def handle_app_update(merchant_id, app_id, request_id):
    """Handle app update for a merchant (e.g., subscription changes)"""
    logger.info(f"[{request_id}] Handling app update for merchant: {merchant_id}")
    
    try:
        # Get current restaurant data
        existing_restaurant = db_config.get_restaurant_by_merchant_id(merchant_id)
        
        if existing_restaurant:
            logger.info(f"[{request_id}] Restaurant found for merchant {merchant_id}")
            
            # Update the last_updated timestamp
            if db_config.supabase_client:
                update_data = {
                    'updated_at': datetime.now(timezone.utc).isoformat()
                }
                
                response = db_config.supabase_client.table("restaurants").update(update_data).eq("merchant_id", merchant_id).execute()
                
                if response.data:
                    logger.info(f"[{request_id}] Restaurant updated: {merchant_id}")
                
                # Fetch updated billing info using get_valid_token to handle token refresh
                logger.info(f"[{request_id}] Fetching updated billing information...")
                
                # Get a valid access token (will auto-refresh if expired)
                token_result = get_valid_token(merchant_id)
                
                if token_result['success']:
                    access_token = token_result['access_token']
                    logger.info(f"[{request_id}] Valid access token obtained")
                    
                    billing_result = fetch_billing_info(access_token, merchant_id, app_id)
                    if billing_result['success']:
                        logger.info(f"[{request_id}] Updated billing info fetched successfully")
                        # Update subscription in database if needed
                        if billing_result.get('billing_info'):
                            try:
                                subscription_result = db_config.insert_clover_subscription(
                                    merchant_id=merchant_id,
                                    billing_response=billing_result
                                )
                                if subscription_result['success']:
                                    logger.info(f"[{request_id}] Subscription updated successfully")
                                else:
                                    logger.warning(f"[{request_id}] Failed to update subscription: {subscription_result.get('error')}")
                            except Exception as sub_error:
                                logger.warning(f"[{request_id}] Error updating subscription: {sub_error}")
                        else:
                            logger.info(f"[{request_id}] No billing info available (normal for merchants without subscriptions)")
                    else:
                        logger.warning(f"[{request_id}] Failed to fetch billing info: {billing_result.get('error')}")
                else:
                    logger.error(f"[{request_id}] Failed to get valid access token: {token_result.get('error')}")
                    if token_result.get('requires_reauth'):
                        logger.error(f"[{request_id}] Merchant needs to re-authenticate. Token refresh failed.")
        else:
            logger.warning(f"[{request_id}] Restaurant not found for merchant {merchant_id}")
        
        logger.info(f"[{request_id}] App update handled successfully for merchant: {merchant_id}")
        
    except Exception as e:
        logger.error(f"[{request_id}] Error handling app update: {str(e)}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")

@app.route('/api/clover/auth_status', methods=['GET'])
def get_auth_status():
    """Get current authentication status and token information including expiration details"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== GETTING AUTH STATUS =====")
    
    # Get merchant_id from query params if provided
    provided_merchant_id = request.args.get('merchant_id')
    if provided_merchant_id:
        logger.info(f"[{request_id}] Using provided merchant_id from request: {provided_merchant_id}")
    
    try:
        merchant_id, access_token = get_merchant_id_and_token(provided_merchant_id)
        
        # Get full token data from database if merchant_id is available
        token_data = None
        refresh_token = None
        access_token_expiration = None
        refresh_token_expiration = None
        token_updated_at = None
        
        if merchant_id:
            token_data = db_config.get_oauth_tokens_by_merchant_id(merchant_id)
            if token_data:
                refresh_token = token_data.get('refresh_token')
                access_token_expiration = token_data.get('access_token_expiration')
                refresh_token_expiration = token_data.get('refresh_token_expiration')
                token_updated_at = token_data.get('token_updated_at')
        
        # Calculate actual expiration status
        current_time = int(datetime.now().timestamp())
        access_token_expired = False
        refresh_token_expired = False
        access_token_expires_in = None
        refresh_token_expires_in = None
        
        if access_token_expiration:
            access_token_expires_in = access_token_expiration - current_time
            access_token_expired = access_token_expires_in <= 0
            
        if refresh_token_expiration:
            refresh_token_expires_in = refresh_token_expiration - current_time
            refresh_token_expired = refresh_token_expires_in <= 0
        
        auth_status = {
            'has_merchant_id': bool(merchant_id),
            'has_access_token': bool(access_token),
            'has_refresh_token': bool(refresh_token),
            'merchant_id': merchant_id,
            'access_token_preview': access_token[:10] + '...' if access_token else None,
            'refresh_token_preview': refresh_token[:10] + '...' if refresh_token else None,
            'access_token_expired': access_token_expired,
            'refresh_token_expired': refresh_token_expired,
            'access_token_expires_in_seconds': access_token_expires_in,
            'refresh_token_expires_in_seconds': refresh_token_expires_in,
            'token_updated_at': token_updated_at,
            'timestamp': datetime.now().isoformat()
        }
        
        # Determine overall status based on token validity
        if not merchant_id or not access_token:
            auth_status['status'] = 'unauthenticated'
            auth_status['message'] = 'No OAuth tokens available. Please complete OAuth flow first.'
            auth_status['action_required'] = 'Re-authenticate via Clover OAuth'
        elif refresh_token_expired:
            auth_status['status'] = 'expired'
            auth_status['message'] = 'Both access token AND refresh token have expired. Re-authentication required.'
            auth_status['action_required'] = 'Re-authenticate via Clover OAuth - go to Clover Merchant Dashboard and reinstall the app'
        elif access_token_expired:
            auth_status['status'] = 'access_token_expired'
            auth_status['message'] = 'Access token expired but refresh token is valid. Token will auto-refresh on next API call.'
            auth_status['action_required'] = None
        else:
            auth_status['status'] = 'authenticated'
            auth_status['message'] = 'OAuth tokens are valid and active'
            auth_status['action_required'] = None
        
        logger.info(f"[{request_id}] Auth status: {auth_status['status']}")
        if access_token_expired:
            logger.warning(f"[{request_id}] Access token expired {abs(access_token_expires_in) if access_token_expires_in else 'unknown'} seconds ago")
        if refresh_token_expired:
            logger.warning(f"[{request_id}] Refresh token expired {abs(refresh_token_expires_in) if refresh_token_expires_in else 'unknown'} seconds ago")
        logger.info(f"[{request_id}] ===== AUTH STATUS FETCHED SUCCESSFULLY =====")
        
        return jsonify(auth_status)
        
    except Exception as e:
        error_msg = f"Error getting auth status: {str(e)}"
        logger.error(f"[{request_id}] ERROR: {error_msg}")
        logger.info(f"[{request_id}] ===== AUTH STATUS FETCH FAILED =====")
        return jsonify({'error': error_msg}), 500

@app.route('/api/clover/menu', methods=['GET'])
def get_menu():
    """Get menu items with categories and modifier groups"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== GETTING MENU =====")
    
    # Check if structured format is requested
    structured = request.args.get('structured', 'false').lower() == 'true'
    
    # Get merchant_id from query params if provided
    provided_merchant_id = request.args.get('merchant_id')
    if provided_merchant_id:
        logger.info(f"[{request_id}] Using provided merchant_id from request: {provided_merchant_id}")
    
    try:
        # Get merchant ID and access token from database (use provided merchant_id if available)
        merchant_id, _ = get_merchant_id_and_token(provided_merchant_id)
        
        if not merchant_id:
            logger.error(f"[{request_id}] ERROR: No merchant ID available")
            return jsonify({'error': 'No merchant ID available. Please complete OAuth flow first.'}), 500
        
        logger.info(f"[{request_id}] Fetching menu from Clover API with merchant ID: {merchant_id}")
        
        # Use the new API request wrapper with automatic token refresh
        items_response = make_clover_api_request(
            f"{CLOVER_BASE_URL}/{merchant_id}/items?expand=modifierGroups",
            method='GET',
            merchant_id=merchant_id
        )
        
        if items_response.status_code != 200:
            error_msg = f"Error fetching menu from Clover API: {items_response.status_code} - {items_response.text}"
            logger.error(f"[{request_id}] ERROR: {error_msg}")
            return jsonify({'error': error_msg}), 500
        
        items = items_response.json().get('elements', [])
        logger.info(f"[{request_id}] Successfully fetched {len(items)} items from Clover")
        
        # Fetch all modifier groups for reference
        logger.info(f"[{request_id}] Fetching modifier groups...")
        all_modifier_groups = fetch_all_modifier_groups_api(merchant_id)
        logger.info(f"[{request_id}] Successfully fetched {len(all_modifier_groups)} modifier groups")
        
        # Process items and organize by category
        menu_items = []
        menu_items_structured = {}  # For structured format: {item_id: {name, price, valid_modifiers: [...]}}
        
        for item in items:
            if not item.get('hidden') and item.get('available'):
                item_id = item.get('id')
                name = item.get('name', 'Unnamed Item')
                description = item.get('description', 'No description available')
                price_cents = item.get('price', 0)
                
                # Safely get category name - handle items with no categories
                categories_list = item.get('categories', {}).get('elements', [])
                if categories_list:
                    category_names = [cat.get('name', 'Unnamed') for cat in categories_list]
                    category_name = category_names[0]
                else:
                    category_name = 'Uncategorized'
                
                # Get modifier groups for this item
                modifier_groups_info = []
                valid_modifiers = []  # Structured list of valid modifiers for this item
                modifier_groups = item.get('modifierGroups', {}).get('elements', [])
                
                for group in modifier_groups:
                    group_id = group.get('id')
                    group_name = group.get('name', 'Unnamed Group')
                    if group_id in all_modifier_groups:
                        modifiers = all_modifier_groups[group_id].get('modifiers', [])
                        if modifiers:
                            modifier_names = [f"{mod.get('name', 'Unnamed')} (+${mod.get('price', 0)/100:.2f})" for mod in modifiers]
                            modifier_groups_info.append(f"{group_name}: {', '.join(modifier_names)}")
                            
                            # Add to structured valid modifiers list
                            for mod in modifiers:
                                valid_modifiers.append({
                                    'id': mod.get('id'),
                                    'name': mod.get('name', 'Unnamed'),
                                    'price': mod.get('price', 0),
                                    'group_id': group_id,
                                    'group_name': group_name
                                })
                
                # Build concise menu item string (name only, with customization hint if applicable)
                # IDs, prices, and descriptions are looked up server-side from menu_items_structured
                if modifier_groups_info:
                    menu_item_str = f"{name} (customizable)"
                else:
                    menu_item_str = name
                
                menu_items.append(menu_item_str)
                
                # Add to structured menu
                menu_items_structured[item_id] = {
                    'id': item_id,
                    'name': name,
                    'description': description,
                    'price': price_cents,
                    'category': category_name,
                    'valid_modifiers': valid_modifiers,
                    'modifier_groups_info': modifier_groups_info
                }
        
        logger.info(f"[{request_id}] ===== MENU FETCHED SUCCESSFULLY =====")
        
        response_data = {
            'success': True,
            'menu_items': menu_items,
            'item_count': len(menu_items)
        }
        
        # Include structured data if requested or always include for validation purposes
        response_data['menu_items_structured'] = menu_items_structured
        
        return jsonify(response_data)
        
    except requests.RequestException as e:
        error_msg = f"Error fetching menu from Clover API: {str(e)}"
        logger.error(f"[{request_id}] ERROR: {error_msg}")
        logger.info(f"[{request_id}] ===== MENU FETCH FAILED =====")
        return jsonify({'error': error_msg}), 500
    except Exception as e:
        error_msg = f"Unexpected error fetching menu: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.info(f"[{request_id}] ===== MENU FETCH FAILED WITH EXCEPTION =====")
        return jsonify({'error': error_msg}), 500

@app.route('/api/clover/modifier_groups', methods=['GET'])
def get_modifier_groups():
    """Get all modifier groups with their modifiers"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== GETTING MODIFIER GROUPS =====")
    
    # Get merchant_id from query params if provided
    provided_merchant_id = request.args.get('merchant_id')
    if provided_merchant_id:
        logger.info(f"[{request_id}] Using provided merchant_id from request: {provided_merchant_id}")
    
    try:
        # Get merchant ID and access token from database (use provided merchant_id if available)
        merchant_id, access_token = get_merchant_id_and_token(provided_merchant_id)
        
        if not merchant_id:
            logger.error(f"[{request_id}] ERROR: No merchant ID available")
            return jsonify({'error': 'No merchant ID available. Please complete OAuth flow first.'}), 500
        
        if not access_token:
            logger.error(f"[{request_id}] ERROR: No access token available")
            return jsonify({'error': 'No access token available. Please complete OAuth flow first.'}), 500
        
        # fetch_all_modifier_groups_api now uses make_clover_api_request which handles tokens internally
        modifier_groups = fetch_all_modifier_groups_api(merchant_id)
        logger.info(f"[{request_id}] Successfully fetched {len(modifier_groups)} modifier groups")
        logger.info(f"[{request_id}] ===== MODIFIER GROUPS FETCHED SUCCESSFULLY =====")
        
        return jsonify({
            'success': True,
            'modifier_groups': modifier_groups,
            'group_count': len(modifier_groups)
        })
        
    except Exception as e:
        error_msg = f"Error fetching modifier groups: {str(e)}"
        logger.error(f"[{request_id}] ERROR: {error_msg}")
        logger.info(f"[{request_id}] ===== MODIFIER GROUPS FETCH FAILED =====")
        return jsonify({'error': error_msg}), 500

@app.route('/api/clover/modifier_groups/<item_id>', methods=['GET'])
def get_modifier_groups_for_item(item_id):
    """Get modifier groups for a specific item"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== GETTING MODIFIER GROUPS FOR ITEM {item_id} =====")
    
    # Get merchant_id from query params if provided
    provided_merchant_id = request.args.get('merchant_id')
    if provided_merchant_id:
        logger.info(f"[{request_id}] Using provided merchant_id from request: {provided_merchant_id}")
    
    try:
        # Get merchant ID and access token from database (use provided merchant_id if available)
        merchant_id, access_token = get_merchant_id_and_token(provided_merchant_id)
        
        if not merchant_id:
            logger.error(f"[{request_id}] ERROR: No merchant ID available")
            return jsonify({'error': 'No merchant ID available. Please complete OAuth flow first.'}), 500
        
        if not access_token:
            logger.error(f"[{request_id}] ERROR: No access token available")
            return jsonify({'error': 'No access token available. Please complete OAuth flow first.'}), 500
        
        modifier_groups = fetch_modifier_groups_for_item_api(item_id, merchant_id, access_token)
        logger.info(f"[{request_id}] Successfully fetched {len(modifier_groups)} modifier groups for item {item_id}")
        logger.info(f"[{request_id}] ===== MODIFIER GROUPS FOR ITEM FETCHED SUCCESSFULLY =====")
        
        return jsonify({
            'success': True,
            'modifier_groups': modifier_groups,
            'item_id': item_id,
            'group_count': len(modifier_groups)
        })
        
    except Exception as e:
        error_msg = f"Error fetching modifier groups for item {item_id}: {str(e)}"
        logger.error(f"[{request_id}] ERROR: {error_msg}")
        logger.info(f"[{request_id}] ===== MODIFIER GROUPS FOR ITEM FETCH FAILED =====")
        return jsonify({'error': error_msg}), 500

# Clover stores tax rates as: 100% = 10,000,000 (so 1% = 100,000).
CLOVER_RATE_PER_PERCENT = 100000


def clover_rate_to_percent(clover_rate):
    """Convert a Clover integer tax rate to a human percentage (e.g. 500000 -> 5.0)."""
    return clover_rate / CLOVER_RATE_PER_PERCENT


def is_real_tax_rate(tax_rate, request_id=''):
    """
    Decide whether a Clover tax-rate object represents an actual tax to apply.

    Clover includes a built-in ``NO_TAX_APPLIED`` system rate (used to mark
    items as non-taxable). Zero-value rates also should not be summed into a
    total or read out to the customer. Percentage taxes carry ``rate``; flat
    taxes carry ``taxAmount``.

    Also logs a loud warning for absurd rates (> 100%), which almost always
    indicate a misconfigured tax rate in the merchant's Clover account
    (e.g. HST stored as 130000000 = 1300% instead of 1300000 = 13%).
    """
    name = tax_rate.get('name', '')
    if name == 'NO_TAX_APPLIED':
        return False

    rate = tax_rate.get('rate')
    tax_amount = tax_rate.get('taxAmount')

    # Not an applicable tax if there is neither a percentage nor a flat amount.
    if not rate and not tax_amount:
        return False

    if rate:
        percent = clover_rate_to_percent(rate)
        if percent > 100:
            logger.warning(
                f"[{request_id}] Tax rate '{name}' is {percent:.2f}% which is likely MISCONFIGURED "
                f"in Clover (stored rate={rate}). A rate like 13% should be stored as "
                f"{int(13 * CLOVER_RATE_PER_PERCENT)}, not {rate}. Fix it in the Clover Dashboard "
                f"under Taxes & Fees, otherwise customers will be charged {percent:.0f}%."
            )

    return True


def fetch_applicable_tax_rates(merchant_id, request_id=''):
    """
    Fetch all tax rates defined for a merchant from the Clover API.

    Returns a list of tax-rate dicts formatted for use on an atomic-order line
    item's ``taxRates`` array, e.g. [{'id': '...', 'name': 'GST', 'rate': 500000}, ...].

    Attaching this full set to each line item ensures Clover applies EVERY
    merchant tax rate (e.g. both GST and HST) instead of only the item's
    single default tax rate. Percentage taxes carry ``rate`` and flat taxes
    carry ``taxAmount``.

    Returns an empty list on any failure so the caller can fall back to
    Clover's default per-item tax behavior.
    """
    try:
        response = make_clover_api_request(
            f"{CLOVER_BASE_URL}/{merchant_id}/tax_rates",
            method='GET',
            merchant_id=merchant_id
        )

        if response.status_code != 200:
            logger.error(f"[{request_id}] Could not fetch tax rates for order (status {response.status_code}): {response.text}")
            return []

        tax_rates_list = response.json().get('elements', [])
        applicable = []

        for tax_rate in tax_rates_list:
            if not is_real_tax_rate(tax_rate, request_id):
                continue

            tax_entry = {'name': tax_rate.get('name', 'Tax')}

            if tax_rate.get('id'):
                tax_entry['id'] = tax_rate['id']

            # Percentage-based tax (e.g. GST 5%, HST 13%) carries 'rate';
            # flat taxes (e.g. redemption fee) carry 'taxAmount'.
            if tax_rate.get('rate') is not None:
                tax_entry['rate'] = tax_rate['rate']
            if tax_rate.get('taxAmount') is not None:
                tax_entry['taxAmount'] = tax_rate['taxAmount']

            applicable.append(tax_entry)

        rate_names = ', '.join(t['name'] for t in applicable) or 'none'
        logger.info(f"[{request_id}] Applying {len(applicable)} tax rate(s) to order line items: {rate_names}")
        return applicable

    except Exception as e:
        logger.error(f"[{request_id}] Error fetching applicable tax rates: {e}")
        return []


@app.route('/api/clover/orders', methods=['POST'])
def create_order():
    """Create a new order in Clover"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== CREATING ORDER =====")
    
    try:
        # Get order data from request first to check for merchant_id
        order_data = request.get_json()
        if not order_data:
            logger.error(f"[{request_id}] ERROR: No order data provided")
            return jsonify({'error': 'No order data provided'}), 400
        
        # Get merchant_id from request body if provided
        provided_merchant_id = order_data.get('merchant_id')
        if provided_merchant_id:
            logger.info(f"[{request_id}] Using provided merchant_id from request: {provided_merchant_id}")
        
        # Get merchant ID and access token from database (use provided merchant_id if available)
        merchant_id, access_token = get_merchant_id_and_token(provided_merchant_id)
        
        if not merchant_id:
            logger.error(f"[{request_id}] ERROR: No merchant ID available")
            return jsonify({'error': 'No merchant ID available. Please complete OAuth flow first.'}), 500
        
        if not access_token:
            logger.error(f"[{request_id}] ERROR: No access token available")
            return jsonify({'error': 'No access token available. Please complete OAuth flow first.'}), 500
        
        customer_name = order_data.get('customer_name')
        customer_phone = order_data.get('customer_phone')
        order_items = order_data.get('order_items', [])
        order_note = order_data.get('order_note')
        
        if not customer_name or not customer_phone or not order_items:
            logger.error(f"[{request_id}] ERROR: Missing required order fields")
            return jsonify({'error': 'Missing required fields: customer_name, customer_phone, order_items'}), 400
        
        logger.info(f"[{request_id}] Creating order for customer: {customer_name}")
        logger.info(f"[{request_id}] Order items count: {len(order_items)}")
        
        # Fetch ALL merchant tax rates (e.g. GST + HST) so we can attach them
        # explicitly to every line item. Referencing an inventory item by ID
        # alone only applies that item's single default tax rate, which caused
        # HST to be dropped from the order total. Explicit taxRates on the line
        # item override the item default and make Clover apply every rate.
        applicable_tax_rates = fetch_applicable_tax_rates(merchant_id, request_id)

        # Build line items
        line_items = []
        total_amount = 0
        
        for item in order_items:
            quantity = item.get('quantity', 1)
            for i in range(quantity):
                # Build note: if item has modifiers, append modifier names (e.g. "with Mango, Oat Milk")
                # This ensures the modifier description shows on the receipt even without modifications API support
                base_note = item.get('note') or ''
                modifier_names = [m['name'] for m in item.get('modifiers', []) if m.get('name')]
                if modifier_names:
                    modifier_note = 'with ' + ', '.join(modifier_names)
                    note = (base_note + ' ' + modifier_note).strip() if base_note else modifier_note
                else:
                    note = base_note or None

                line_item = {
                    'item': {
                        'id': item['id']
                    },
                    'price': item['price'],
                    'note': note,
                }

                # Attach all merchant tax rates (e.g. GST + HST) so Clover
                # applies every applicable tax to this line item. Without this,
                # only the item's single default tax rate (GST) is applied.
                if applicable_tax_rates:
                    line_item['taxRates'] = applicable_tax_rates
                
                # Add modifications (modifiers) if present
                if item.get('modifiers'):
                    modifications = []
                    for modifier in item['modifiers']:
                        modifier_quantity = modifier.get('quantity', 1)
                        for j in range(modifier_quantity):
                            # Correct Clover atomic orders modification format:
                            # { "modifier": {
                            #     "available": "true",               ← string
                            #     "price":     "0",                  ← string (cents)
                            #     "name":      "Mango",              ← inside modifier
                            #     "modifierGroup": { "id": "GRP_ID" } ← required to match modifier
                            # } }
                            # modifier 'id' IS sent so Clover links back to the menu modifier record.

                            # Get modifier group ID (look up from Clover API if not already stored)
                            modifier_group_id = modifier.get('modifier_group_id')
                            if not modifier_group_id and modifier.get('id'):
                                modifier_group_id = get_modifier_group_for_modifier_api(modifier['id'], merchant_id, access_token)

                            # Clover atomic_order/orders schema does NOT accept 'id' inside the modifier
                            # object of a modifications entry — that causes a 400 data validation error.
                            # Clover matches the modifier via modifierGroup.id + name.
                            modifier_obj = {
                                'available':     'true',                           # string, as Clover expects
                                'price':         str(modifier.get('price', 0)),    # string, as Clover expects
                                'name':          modifier['name'],
                            }

                            if modifier_group_id:
                                modifier_obj['modifierGroup'] = {'id': modifier_group_id}
                            else:
                                logger.warning(f"[{request_id}] Could not find modifierGroup for modifier '{modifier['name']}' — modifier may not appear on receipt")

                            modifications.append({'modifier': modifier_obj})
                    
                    if modifications:
                        line_item['modifications'] = modifications
                
                line_items.append(line_item)
                total_amount += item['price']
        
        # Create the request payload
        request_payload = {
            "orderCart": {
                "currency": "cad",
                "customers": [
                    {
                        "firstName": customer_name,
                        "phoneNumber": customer_phone
                    }
                ],
                "note": f"Order via Voice Assistant | {order_note}" if order_note else "Order via Voice Assistant",
                "groupLineItems": False,  # Must be False — True merges all same-item lines, dropping modifier details
                "lineItems": line_items
            }
        }
        
        # Get headers with access token
        headers = get_clover_headers(access_token, merchant_id)

        logger.info(f"[{request_id}] Sending order to Clover API...")
        logger.debug(f"[{request_id}] Request payload: {request_payload}")
        response = requests.post(
            f"{CLOVER_BASE_URL}/{merchant_id}/atomic_order/orders",
            json=request_payload,
            headers=headers
        )
        
        # Log Clover's response body BEFORE raise_for_status so errors are always visible
        if not response.ok:
            logger.error(f"[{request_id}] Clover API error {response.status_code}: {response.text}")
        
        response.raise_for_status()
        
        order_result = response.json()
        logger.info(f"[{request_id}] Order created successfully: {order_result}")
        logger.info(f"[{request_id}] ===== ORDER CREATED SUCCESSFULLY =====")
        
        return jsonify({
            'success': True,
            'order': order_result,
            'total_amount': total_amount
        })
        
    except requests.RequestException as e:
        error_msg = f"Error creating order in Clover API: {str(e)}"
        logger.error(f"[{request_id}] ERROR: {error_msg}")
        logger.info(f"[{request_id}] ===== ORDER CREATION FAILED =====")
        return jsonify({'error': error_msg}), 500
    except Exception as e:
        error_msg = f"Unexpected error creating order: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.info(f"[{request_id}] ===== ORDER CREATION FAILED WITH EXCEPTION =====")
        return jsonify({'error': error_msg}), 500

@app.route('/api/clover/tax_rates', methods=['GET'])
def get_tax_rates():
    """Get merchant tax rates"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== GETTING TAX RATES =====")
    
    # Get merchant_id from query params if provided
    provided_merchant_id = request.args.get('merchant_id')
    if provided_merchant_id:
        logger.info(f"[{request_id}] Using provided merchant_id from request: {provided_merchant_id}")
    
    try:
        # Get merchant ID from database (use provided merchant_id if available)
        merchant_id, _ = get_merchant_id_and_token(provided_merchant_id)
        
        if not merchant_id:
            logger.error(f"[{request_id}] ERROR: No merchant ID available")
            return jsonify({'error': 'No merchant ID available. Please complete OAuth flow first.'}), 500
        
        logger.info(f"[{request_id}] Fetching tax rates for merchant: {merchant_id}")
        
        # Use the API request wrapper with automatic token refresh
        response = make_clover_api_request(
            f"{CLOVER_BASE_URL}/{merchant_id}/tax_rates",
            method='GET',
            merchant_id=merchant_id
        )
        
        if response.status_code != 200:
            error_msg = f"Error fetching tax rates from Clover API: {response.status_code} - {response.text}"
            logger.error(f"[{request_id}] ERROR: {error_msg}")
            return jsonify({
                'success': False,
                'error': error_msg,
                'tax_rates': [],
                'default_rate': 8.0,
                'combined_rate': 8.0,
                'applied_tax_names': ['Tax']
            }), 200  # Return 200 with fallback
        
        tax_data = response.json()
        tax_rates_list = tax_data.get('elements', [])
        
        # Find default tax rate
        default_rate = 8.0  # Fallback
        default_tax = None
        
        for tax_rate in tax_rates_list:
            if tax_rate.get('isDefault'):
                default_tax = tax_rate
                break
        
        # If no default, use first tax rate
        if not default_tax and tax_rates_list:
            default_tax = tax_rates_list[0]
        
        # Convert Clover rate to percentage (Clover format: 1% = 100,000)
        if default_tax and 'rate' in default_tax:
            clover_rate = default_tax['rate']
            default_rate = clover_rate_to_percent(clover_rate)
            logger.info(f"[{request_id}] Default tax rate: {default_rate}% ({default_tax.get('name', 'Tax')})")

        # Combine ALL real percentage-based tax rates (e.g. GST + HST) so the
        # quoted total matches the order created in Clover, which applies every
        # rate. Skips the built-in NO_TAX_APPLIED system rate and zero rates.
        combined_rate = 0.0
        applied_tax_names = []
        for tax_rate in tax_rates_list:
            if not is_real_tax_rate(tax_rate, request_id):
                continue
            if tax_rate.get('rate'):
                combined_rate += clover_rate_to_percent(tax_rate['rate'])
                applied_tax_names.append(tax_rate.get('name', 'Tax'))

        # Fall back to the default single rate if no percentage rates were found.
        if combined_rate == 0.0:
            combined_rate = default_rate
            applied_tax_names = [default_tax.get('name', 'Tax')] if default_tax else ['Tax']

        logger.info(f"[{request_id}] Combined tax rate: {combined_rate}% ({', '.join(applied_tax_names)})")
        logger.info(f"[{request_id}] Successfully fetched {len(tax_rates_list)} tax rates")
        logger.info(f"[{request_id}] ===== TAX RATES FETCHED SUCCESSFULLY =====")
        
        return jsonify({
            'success': True,
            'tax_rates': tax_rates_list,
            'default_rate': round(default_rate, 2),
            'default_tax_name': default_tax.get('name', 'Tax') if default_tax else 'Tax',
            'combined_rate': round(combined_rate, 2),
            'applied_tax_names': applied_tax_names
        })
        
    except Exception as e:
        error_msg = f"Unexpected error fetching tax rates: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.info(f"[{request_id}] ===== TAX RATES FETCH FAILED =====")
        return jsonify({
            'success': False,
            'error': error_msg,
            'tax_rates': [],
            'default_rate': 8.0,
            'combined_rate': 8.0,
            'applied_tax_names': ['Tax']
        }), 200  # Return 200 with fallback

@app.route('/api/clover/billing_info', methods=['GET'])
def get_billing_info():
    """Get billing information for the merchant"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== GETTING BILLING INFO =====")
    
    try:
        # Get merchant ID and access token from database
        merchant_id, access_token = get_merchant_id_and_token()
        
        if not merchant_id:
            logger.error(f"[{request_id}] ERROR: No merchant ID available")
            return jsonify({'error': 'No merchant ID available. Please complete OAuth flow first.'}), 500
        
        if not access_token:
            logger.error(f"[{request_id}] ERROR: No access token available")
            return jsonify({'error': 'No access token available. Please complete OAuth flow first.'}), 500
        
        # Optional: Get app_id from query params, otherwise use default CLOVER_CLIENT_ID
        app_id = request.args.get('app_id', CLOVER_CLIENT_ID)
        
        logger.info(f"[{request_id}] Fetching billing info for merchant: {merchant_id}, app: {app_id}")
        
        # Fetch billing info
        billing_result = fetch_billing_info(access_token, merchant_id, app_id)
        
        if billing_result['success']:
            logger.info(f"[{request_id}] ===== BILLING INFO FETCHED SUCCESSFULLY =====")
            return jsonify({
                'success': True,
                'billing_info': billing_result.get('billing_info'),
                'message': billing_result.get('message'),
                'full_response': billing_result.get('full_response')
            })
        else:
            logger.error(f"[{request_id}] ERROR: Failed to fetch billing info")
            logger.info(f"[{request_id}] ===== BILLING INFO FETCH FAILED =====")
            return jsonify({
                'success': False,
                'error': billing_result.get('error')
            }), 500
        
    except Exception as e:
        error_msg = f"Unexpected error fetching billing info: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.info(f"[{request_id}] ===== BILLING INFO FETCH FAILED WITH EXCEPTION =====")
        return jsonify({'error': error_msg}), 500

def get_modifier_group_for_modifier_api(modifier_id: str, merchant_id: str, access_token: str) -> str:
    """
    Get the modifier group ID for a given modifier ID.
    
    Args:
        modifier_id (str): The modifier ID to find the group for.
        merchant_id (str): The merchant ID to use for API calls.
        access_token (str): The access token to use for API calls.
    
    Returns:
        str: The modifier group ID if found, None otherwise.
    """
    try:
        # Get headers with access token
        headers = get_clover_headers(access_token, merchant_id)
        
        # Fetch all modifier groups and search for the modifier
        response = requests.get(
            f"{CLOVER_BASE_URL}/{merchant_id}/modifier_groups",
            headers=headers
        )
        response.raise_for_status()
        
        groups_data = response.json().get('elements', [])
        
        for group in groups_data:
            group_id = group.get('id')
            if group_id:
                # Fetch modifiers for this group
                modifiers_response = requests.get(
                    f"{CLOVER_BASE_URL}/{merchant_id}/modifier_groups/{group_id}/modifiers",
                    headers=headers
                )
                if modifiers_response.status_code == 200:
                    modifiers_data = modifiers_response.json().get('elements', [])
                    for modifier in modifiers_data:
                        if modifier.get('id') == modifier_id:
                            return group_id
        
        return None
        
    except Exception as e:
        logger.error(f"Error getting modifier group for modifier {modifier_id}: {e}")
        return None

def fetch_all_modifier_groups_api(merchant_id: str) -> dict:
    """
    Fetch all modifier groups and their modifiers.
    
    Args:
        merchant_id (str): The merchant ID to use for API calls.
    
    Returns:
        dict: Dictionary mapping modifier group IDs to their data including modifiers.
    """
    try:
        # Use the new API request wrapper with automatic token refresh
        response = make_clover_api_request(
            f"{CLOVER_BASE_URL}/{merchant_id}/modifier_groups",
            method='GET',
            merchant_id=merchant_id
        )
        
        if response.status_code != 200:
            logger.error(f"Failed to fetch modifier groups: {response.status_code} - {response.text}")
            return {}
        
        groups_data = response.json().get('elements', [])
        modifier_groups = {}
        
        for group in groups_data:
            group_id = group.get('id')
            if group_id:
                # Fetch modifiers for this group
                modifiers_response = make_clover_api_request(
                    f"{CLOVER_BASE_URL}/{merchant_id}/modifier_groups/{group_id}/modifiers",
                    method='GET',
                    merchant_id=merchant_id
                )
                
                if modifiers_response.status_code == 200:
                    modifiers_data = modifiers_response.json().get('elements', [])
                    group['modifiers'] = modifiers_data
                else:
                    group['modifiers'] = []
                
                modifier_groups[group_id] = group
        
        return modifier_groups
        
    except Exception as e:
        logger.error(f"Error fetching all modifier groups: {e}")
        return {}

def fetch_modifier_groups_for_item_api(item_id: str, merchant_id: str, access_token: str) -> list:
    """
    Fetch modifier groups associated with a specific item.
    
    Args:
        item_id (str): The item ID to fetch modifier groups for.
        merchant_id (str): The merchant ID to use for API calls.
        access_token (str): The access token to use for API calls.
    
    Returns:
        list: List of modifier groups with their modifiers.
    """
    try:
        # Get headers with access token
        headers = get_clover_headers(access_token, merchant_id)
        
        # Fetch item with modifier groups expanded
        response = requests.get(
            f"{CLOVER_BASE_URL}/{merchant_id}/items/{item_id}?expand=modifierGroups",
            headers=headers
        )
        response.raise_for_status()
        
        item_data = response.json()
        modifier_groups = item_data.get('modifierGroups', {}).get('elements', [])
        
        # For each modifier group, fetch its modifiers
        for group in modifier_groups:
            group_id = group.get('id')
            if group_id:
                # Fetch modifiers for this group
                modifiers_response = requests.get(
                    f"{CLOVER_BASE_URL}/{merchant_id}/modifier_groups/{group_id}/modifiers",
                    headers=headers
                )
                if modifiers_response.status_code == 200:
                    modifiers_data = modifiers_response.json().get('elements', [])
                    group['modifiers'] = modifiers_data
                else:
                    group['modifiers'] = []
        
        return modifier_groups
        
    except Exception as e:
        logger.error(f"Error fetching modifier groups for item {item_id}: {e}")
        return []

def fetch_merchant_details(access_token, merchant_id, token_response=None):
    """Helper function to fetch merchant details from Clover API"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== FETCHING MERCHANT DETAILS =====")
    
    try:
        logger.info(f"[{request_id}] Fetching merchant details for merchant_id: {merchant_id}")
        
        # Prepare request to Clover API
        merchant_url =  CLOVER_BASE_URL + f"/{merchant_id}/"
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json'
        }
        
        logger.info(f"[{request_id}] Making request to Clover API:")
        logger.info(f"[{request_id}]   - URL: {merchant_url}")
        logger.info(f"[{request_id}]   - Headers: {headers}")
        
        # Make GET request to Clover API
        response = requests.get(merchant_url, headers=headers)
        
        logger.info(f"[{request_id}] Clover API Response received:")
        logger.info(f"[{request_id}]   - Status Code: {response.status_code}")
        
        if response.status_code == 200:
            merchant_data = response.json()
            logger.info(f"[{request_id}] SUCCESS: Merchant details retrieved successfully!")
            logger.info(f"[{request_id}] Merchant data keys: {list(merchant_data.keys())}")
            
            # Extract specific fields
            merchant_info = {
                'id': merchant_data.get('id'),
                'name': merchant_data.get('name'),
                'customerContactEmail': merchant_data.get('customerContactEmail'),
                'address': merchant_data.get('address'),
                'phone': merchant_data.get('phone'),
                'website': merchant_data.get('website'),
                'timezone': merchant_data.get('timezone'),
                'currency': merchant_data.get('currency'),
                'merchant_id': merchant_id,
                'access_token': access_token,
                'refresh_token': token_response.get('refresh_token') if token_response else None,
                'access_token_expiration': token_response.get('access_token_expiration') if token_response else None,
                'refresh_token_expiration': token_response.get('refresh_token_expiration') if token_response else None,
                'token_updated_at': datetime.now().isoformat()
            }
            
            logger.info(f"[{request_id}] Extracted merchant info:")
            for key, value in merchant_info.items():
                if value:
                    logger.info(f"[{request_id}]   - {key}: {value}")
            
            logger.info(f"[{request_id}] ===== MERCHANT DETAILS FETCHED SUCCESSFULLY =====")
            
            # Handle address details if it's a reference
            address_result = None
            if isinstance(merchant_data.get('address'), dict) and 'href' in merchant_data.get('address', {}):
                address_href = merchant_data['address']['href']
                logger.info(f"[{request_id}] Address is a reference, fetching details from: {address_href}")
                
                # Fetch address details using the same access token
                address_result = fetch_address_details(access_token, address_href)
                
                if address_result['success']:
                    logger.info(f"[{request_id}] Address details fetched successfully")
                    # Update merchant_info with actual address data
                    merchant_info['address'] = address_result['address']
                else:
                    logger.warning(f"[{request_id}] Failed to fetch address details: {address_result.get('error')}")
                    # Keep the original address reference if fetch fails
                    merchant_info['address'] = merchant_data.get('address')
            
            # Insert restaurant data into database FIRST (before fetching billing info)
            restaurant_result = None
            logger.info(f"[{request_id}] Inserting restaurant data into database...")
            try:
                # Check if restaurant already exists
                existing_restaurant = db_config.get_restaurant_by_merchant_id(merchant_id)
                
                if existing_restaurant:
                    logger.info(f"[{request_id}] Restaurant already exists in database with ID: {existing_restaurant.get('id')}")
                    restaurant_result = {
                        'success': True,
                        'data': existing_restaurant,
                        'message': 'Restaurant already exists'
                    }
                    
                    # IMPORTANT: Update OAuth tokens for existing restaurant
                    logger.info(f"[{request_id}] Updating OAuth tokens for existing restaurant...")
                    token_update_result = db_config.save_oauth_tokens(
                        merchant_id=merchant_id,
                        access_token=access_token,
                        refresh_token=merchant_info.get('refresh_token'),
                        access_token_expiration=merchant_info.get('access_token_expiration'),
                        refresh_token_expiration=merchant_info.get('refresh_token_expiration')
                    )
                    if token_update_result['success']:
                        logger.info(f"[{request_id}] OAuth tokens updated successfully for existing restaurant")
                        restaurant_result['tokens_updated'] = True
                    else:
                        logger.error(f"[{request_id}] Failed to update OAuth tokens: {token_update_result.get('error')}")
                        restaurant_result['tokens_updated'] = False
                    
                    # If we have address details and restaurant exists, update the address
                    if address_result and address_result['success']:
                        logger.info(f"[{request_id}] Updating existing restaurant with address details...")
                        address_update_result = update_restaurant_address(merchant_id, address_result['address'])
                        if address_update_result['success']:
                            logger.info(f"[{request_id}] Restaurant address updated successfully")
                            restaurant_result['address_updated'] = True
                        else:
                            logger.warning(f"[{request_id}] Failed to update restaurant address: {address_update_result.get('error')}")
                            restaurant_result['address_updated'] = False
                else:
                    # Insert new restaurant
                    restaurant_result = db_config.insert_restaurant(merchant_info)
                    if restaurant_result['success']:
                        logger.info(f"[{request_id}] Restaurant inserted successfully with ID: {restaurant_result['data'].get('id')}")
                       
                        # If we have address details, update the newly inserted restaurant
                        if address_result and address_result['success']:
                            logger.info(f"[{request_id}] Updating newly inserted restaurant with address details...")
                            address_update_result = update_restaurant_address(merchant_id, address_result['address'])
                            if address_update_result['success']:
                                logger.info(f"[{request_id}] Restaurant address updated successfully")
                                restaurant_result['address_updated'] = True
                            else:
                                logger.warning(f"[{request_id}] Failed to update restaurant address: {address_update_result.get('error')}")
                                restaurant_result['address_updated'] = False
                    else:
                        logger.error(f"[{request_id}] Failed to insert restaurant: {restaurant_result.get('error')}")
                        
            except Exception as e:
                logger.error(f"[{request_id}] Error during restaurant database operation: {e}")
                restaurant_result = {
                    'success': False,
                    'error': f'Database operation failed: {str(e)}'
                }
            
            # Now fetch billing information AFTER restaurant is saved in database
            billing_result = None
            subscription_result = None
            logger.info(f"[{request_id}] Fetching billing information...")
            try:
                billing_result = fetch_billing_info(access_token, merchant_id)
                if billing_result['success']:
                    if billing_result.get('billing_info'):
                        logger.info(f"[{request_id}] Billing info fetched successfully")
                        merchant_info['billing_info'] = billing_result['billing_info']
                        
                        # Insert subscription data into database (restaurant already exists now)
                        logger.info(f"[{request_id}] Inserting subscription data into database...")
                        try:
                            subscription_result = db_config.insert_clover_subscription(
                                merchant_id=merchant_id,
                                billing_response=billing_result
                            )
                            
                            if subscription_result['success']:
                                logger.info(f"[{request_id}] Subscription inserted successfully with ID: {subscription_result.get('subscription_id')}")
                            else:
                                logger.warning(f"[{request_id}] Failed to insert subscription: {subscription_result.get('error')}")
                        except Exception as sub_error:
                            logger.error(f"[{request_id}] Exception inserting subscription: {sub_error}")
                            subscription_result = {'success': False, 'error': str(sub_error)}
                    else:
                        logger.info(f"[{request_id}] No billing info available (normal for new merchants)")
                        merchant_info['billing_info'] = None
                else:
                    logger.warning(f"[{request_id}] Failed to fetch billing info: {billing_result.get('error')}")
                    merchant_info['billing_info'] = None
            except Exception as billing_error:
                logger.error(f"[{request_id}] Exception fetching billing info: {billing_error}")
                merchant_info['billing_info'] = None
                billing_result = {'success': False, 'error': str(billing_error)}
            
            return {
                'success': True,
                'merchant': merchant_info,
                'full_response': merchant_data,
                'database_result': restaurant_result,
                'address_result': address_result,
                'billing_result': billing_result,
                'subscription_result': subscription_result
            }
            
        else:
            error_details = f"Failed to fetch merchant details: {response.status_code} - {response.text}"
            logger.error(f"[{request_id}] ERROR: Failed to fetch merchant details!")
            logger.error(f"[{request_id}] Error details: {error_details}")
            logger.error(f"[{request_id}] Request URL: {merchant_url}")
            logger.error(f"[{request_id}] Request Headers: {headers}")
            logger.error(f"[{request_id}] Response Status: {response.status_code}")
            logger.error(f"[{request_id}] Response Text: {response.text}")
            
            logger.info(f"[{request_id}] ===== MERCHANT DETAILS FETCH FAILED =====")
            return {
                'success': False,
                'error': error_details
            }
    
    except Exception as e:
        error_msg = f"Error fetching merchant details: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")
        logger.error(f"[{request_id}] Exception details: {str(e)}")
        logger.info(f"[{request_id}] ===== MERCHANT DETAILS FETCH FAILED WITH EXCEPTION =====")
        
        return {
            'success': False,
            'error': error_msg
        }

def fetch_billing_info(access_token, merchant_id, app_id=None):
    """Helper function to fetch billing information from Clover API"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== FETCHING BILLING INFO =====")
    
    try:
        # Use CLOVER_CLIENT_ID as app_id if not provided
        if not app_id:
            app_id = CLOVER_CLIENT_ID
        
        billing_url = f"https://api.clover.com/v3/apps/{app_id}/merchants/{merchant_id}/billing_info"
        logger.info(f"[{request_id}] Fetching billing info for merchant: {merchant_id}, app: {app_id}")
        
        # Prepare request to Clover API
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json'
        }
        
        logger.info(f"[{request_id}] Making request to Clover API:")
        logger.info(f"[{request_id}]   - URL: {billing_url}")
        logger.info(f"[{request_id}]   - Headers: Authorization: Bearer {access_token[:10]}...")
        
        # Make GET request to Clover API
        response = requests.get(billing_url, headers=headers)
        
        logger.info(f"[{request_id}] Clover API Response received:")
        logger.info(f"[{request_id}]   - Status Code: {response.status_code}")
        
        if response.status_code == 200:
            billing_data = response.json()
            logger.info(f"[{request_id}] SUCCESS: Billing info retrieved successfully!")
            logger.info(f"[{request_id}] Billing data keys: {list(billing_data.keys())}")
            
            # Extract billing fields (based on Clover API response structure)
            billing_info = {
                'plan': billing_data.get('plan'),
                'active': billing_data.get('active'),
                'state': billing_data.get('state'),
                'created_time': billing_data.get('createdTime'),
                'modified_time': billing_data.get('modifiedTime'),
                'trial_end_time': billing_data.get('trialEndTime'),
                'app_subscription': billing_data.get('appSubscription'),
                'app_metered': billing_data.get('appMetered'),
            }
            
            logger.info(f"[{request_id}] Extracted billing info:")
            for key, value in billing_info.items():
                if value is not None:
                    logger.info(f"[{request_id}]   - {key}: {value}")
            
            logger.info(f"[{request_id}] ===== BILLING INFO FETCHED SUCCESSFULLY =====")
            return {
                'success': True,
                'billing_info': billing_info,
                'full_response': billing_data
            }
            
        elif response.status_code == 404:
            logger.warning(f"[{request_id}] No billing info found (404) - This is normal for new apps/merchants")
            logger.info(f"[{request_id}] ===== BILLING INFO NOT FOUND (OK) =====")
            return {
                'success': True,
                'billing_info': None,
                'message': 'No billing info available for this merchant/app combination'
            }
            
        else:
            error_details = f"Failed to fetch billing info: {response.status_code} - {response.text}"
            logger.error(f"[{request_id}] ERROR: Failed to fetch billing info!")
            logger.error(f"[{request_id}] Error details: {error_details}")
            logger.error(f"[{request_id}] Request URL: {billing_url}")
            logger.error(f"[{request_id}] Response Status: {response.status_code}")
            logger.error(f"[{request_id}] Response Text: {response.text}")
            
            logger.info(f"[{request_id}] ===== BILLING INFO FETCH FAILED =====")
            return {
                'success': False,
                'error': error_details
            }
    
    except Exception as e:
        error_msg = f"Error fetching billing info: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")
        logger.error(f"[{request_id}] Exception details: {str(e)}")
        logger.info(f"[{request_id}] ===== BILLING INFO FETCH FAILED WITH EXCEPTION =====")
        
        return {
            'success': False,
            'error': error_msg
        }

def fetch_address_details(access_token, address_href):
    """Helper function to fetch address details from Clover API"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== FETCHING ADDRESS DETAILS =====")
    
    try:
        logger.info(f"[{request_id}] Fetching address details from: {address_href}")
        
        # Prepare request to Clover API
        headers = {
            'Authorization': f'Bearer {access_token}',
            'Content-Type': 'application/json'
        }
        
        logger.info(f"[{request_id}] Making request to Clover API:")
        logger.info(f"[{request_id}]   - URL: {address_href}")
        logger.info(f"[{request_id}]   - Headers: {headers}")
        
        # Make GET request to Clover API
        response = requests.get(address_href, headers=headers)
        
        logger.info(f"[{request_id}] Clover API Response received:")
        logger.info(f"[{request_id}]   - Status Code: {response.status_code}")
        
        if response.status_code == 200:
            address_data = response.json()
            logger.info(f"[{request_id}] SUCCESS: Address details retrieved successfully!")
            logger.info(f"[{request_id}] Address data keys: {list(address_data.keys())}")
            
            # Extract address fields
            address_info = {
                'address1': address_data.get('address1'),
                'address2': address_data.get('address2'),
                'city': address_data.get('city'),
                'state': address_data.get('state'),
                'zip': address_data.get('zip'),
                'country': address_data.get('country')
            }
            
            logger.info(f"[{request_id}] Extracted address info:")
            for key, value in address_info.items():
                if value:
                    logger.info(f"[{request_id}]   - {key}: {value}")
            
            logger.info(f"[{request_id}] ===== ADDRESS DETAILS FETCHED SUCCESSFULLY =====")
            return {
                'success': True,
                'address': address_info,
                'full_response': address_data
            }
            
        else:
            error_details = f"Failed to fetch address details: {response.status_code} - {response.text}"
            logger.error(f"[{request_id}] ERROR: Failed to fetch address details!")
            logger.error(f"[{request_id}] Error details: {error_details}")
            logger.error(f"[{request_id}] Request URL: {address_href}")
            logger.error(f"[{request_id}] Request Headers: {headers}")
            logger.error(f"[{request_id}] Response Status: {response.status_code}")
            logger.error(f"[{request_id}] Response Text: {response.text}")
            
            logger.info(f"[{request_id}] ===== ADDRESS DETAILS FETCH FAILED =====")
            return {
                'success': False,
                'error': error_details
            }
    
    except Exception as e:
        error_msg = f"Error fetching address details: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")
        logger.error(f"[{request_id}] Exception details: {str(e)}")
        logger.info(f"[{request_id}] ===== ADDRESS DETAILS FETCH FAILED WITH EXCEPTION =====")
        
        return {
            'success': False,
            'error': error_msg
        }

def update_restaurant_address(merchant_id, address_info):
    """Helper function to update restaurant address in database"""
    request_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
    logger.info(f"[{request_id}] ===== UPDATING RESTAURANT ADDRESS =====")
    
    try:
        if not db_config.supabase_client:
            logger.error(f"[{request_id}] Supabase client not initialized")
            return {
                'success': False,
                'error': 'Database connection not available'
            }
        
        # Prepare address data for update
        update_data = {
            'address_line1': address_info.get('address1', 'Address to be updated'),
            'address_line2': address_info.get('address2'),
            'city': address_info.get('city', 'City to be updated'),
            'state': address_info.get('state', 'State to be updated'),
            'postal_code': address_info.get('zip', '00000'),
            'country': address_info.get('country', 'USA')
        }
        
        logger.info(f"[{request_id}] Updating restaurant address for merchant_id: {merchant_id}")
        logger.info(f"[{request_id}] Update data: {update_data}")
        
        # Update the restaurant record
        response = db_config.supabase_client.table("restaurants").update(update_data).eq("merchant_id", merchant_id).execute()
        
        if response.data:
            updated_restaurant = response.data[0]
            logger.info(f"[{request_id}] SUCCESS: Restaurant address updated successfully!")
            logger.info(f"[{request_id}] Updated restaurant ID: {updated_restaurant.get('id')}")
            logger.info(f"[{request_id}] ===== RESTAURANT ADDRESS UPDATED SUCCESSFULLY =====")
            return {
                'success': True,
                'data': updated_restaurant,
                'message': 'Restaurant address updated successfully'
            }
        else:
            logger.error(f"[{request_id}] No data returned from update operation")
            logger.info(f"[{request_id}] ===== RESTAURANT ADDRESS UPDATE FAILED =====")
            return {
                'success': False,
                'error': 'No data returned from update operation'
            }
            
    except Exception as e:
        error_msg = f"Error updating restaurant address: {str(e)}"
        logger.error(f"[{request_id}] EXCEPTION: {error_msg}")
        logger.error(f"[{request_id}] Exception type: {type(e).__name__}")
        logger.error(f"[{request_id}] Exception details: {str(e)}")
        logger.info(f"[{request_id}] ===== RESTAURANT ADDRESS UPDATE FAILED WITH EXCEPTION =====")
        
        return {
            'success': False,
            'error': error_msg
        }


if __name__ == '__main__':
    # Detect environment - only use RAILWAY_ENVIRONMENT to detect production (not PORT)
    # PORT can be set locally for development without triggering production mode
    is_production = os.getenv("RAILWAY_ENVIRONMENT") is not None
    FLASK_PORT = int(os.getenv("PORT", 5001))
    
    logger.info("=" * 60)
    if is_production:
        logger.info("STARTING CLOVER OAUTH API SERVER - PRODUCTION MODE")
        logger.info(f"Railway PORT environment variable: {os.getenv('PORT')}")
        logger.info(f"Public URL: https://voiceagent-production-252e.up.railway.app")
    else:
        logger.info("STARTING CLOVER OAUTH API SERVER - DEVELOPMENT MODE")
        logger.info("Running in local development environment")
    
    logger.info("=" * 60)
    logger.info(f"Actual port being used: {FLASK_PORT}")
    logger.info(f"Host binding: 0.0.0.0")
    logger.info(f"Server will start on: http://0.0.0.0:{FLASK_PORT}")
    logger.info(f"Public URL: https://voiceagent-production-252e.up.railway.app")
    logger.info(f"Exchange token endpoint: http://0.0.0.0:{FLASK_PORT}/exchange_token")
    logger.info(f"Health check endpoint: http://0.0.0.0:{FLASK_PORT}/health")
    logger.info(f"Logs endpoint: http://0.0.0.0:{FLASK_PORT}/logs")
    logger.info(f"Auth status endpoint: http://0.0.0.0:{FLASK_PORT}/api/clover/auth_status")
    logger.info(f"Menu endpoint: http://0.0.0.0:{FLASK_PORT}/api/clover/menu")
    logger.info(f"Modifier groups endpoint: http://0.0.0.0:{FLASK_PORT}/api/clover/modifier_groups")
    logger.info(f"Create order endpoint: http://0.0.0.0:{FLASK_PORT}/api/clover/orders")
    logger.info(f"Clover webhook endpoint: http://0.0.0.0:{FLASK_PORT}/webhooks/clover")
    logger.info(f"Note: All API endpoints now use OAuth tokens instead of environment variables")
    logger.info(f"Note: Merchant details are automatically fetched after token exchange")
    logger.info(f"Clover Client ID: {CLOVER_CLIENT_ID}")
    logger.info(f"Clover Token URL: {CLOVER_TOKEN_URL}")
    logger.info("=" * 60)
    
    # Enable debug mode for local development
    # Disable reloader to prevent infinite restart loop when running via start_services.py
    debug_mode = not is_production
    app.run(debug=debug_mode, host='0.0.0.0', port=FLASK_PORT, use_reloader=False) 