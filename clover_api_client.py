"""
Clover API Client for making requests to the Flask app endpoints.
This module provides a clean interface for the voice agent to interact with Clover data
without making direct API calls.
"""

import requests
import logging
from typing import Optional, List, Dict, Any
import os

logger = logging.getLogger(__name__)

class CloverAPIClient:
    """Client for making requests to the Flask app Clover API endpoints."""
    
    def __init__(self, base_url: str = None, merchant_id: str = None):
        """
        Initialize the Clover API client.
        
        Args:
            base_url (str): Base URL of the Flask app. If not provided, will use CLOVER_API_BASE_URL 
                           environment variable, or fallback to http://127.0.0.1:5001 for development
            merchant_id (str): Optional merchant ID to use for all API calls.
                              If not provided, the Flask API will use its default merchant lookup.
        """
        # Get base URL from environment variable or use provided/default
        if base_url is None:
            base_url = os.getenv("CLOVER_API_BASE_URL")
            if base_url is None:
                # Use 127.0.0.1:5001 for development testing
                base_url = "http://127.0.0.1:5001"
        
        self.base_url = base_url.rstrip('/')
        self._merchant_id = merchant_id
        self.session = requests.Session()
        
        # Set default headers
        self.session.headers.update({
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        })
        
        # Detect environment - only use RAILWAY_ENVIRONMENT (not PORT)
        is_production = os.getenv("RAILWAY_ENVIRONMENT") is not None
        env_mode = "Production" if is_production else "Development"
        
        logger.debug(f"Clover API Client initialized in {env_mode} mode")
        logger.debug(f"Base URL: {self.base_url}")
        if merchant_id:
            logger.debug(f"Merchant ID: {merchant_id}")
    
    @property
    def merchant_id(self) -> Optional[str]:
        """Get the current merchant ID."""
        return self._merchant_id
    
    @merchant_id.setter
    def merchant_id(self, value: str):
        """Set the merchant ID for all API calls."""
        self._merchant_id = value
        if value:
            logger.info(f"Clover API Client merchant_id set to: {value}")
    
    def _get_params_with_merchant(self, params: Dict = None) -> Dict:
        """Add merchant_id to params if set."""
        if params is None:
            params = {}
        if self._merchant_id:
            params['merchant_id'] = self._merchant_id
        return params
    
    def get_menu(self, structured: bool = False) -> Dict[str, Any]:
        """
        Get menu items from the Flask app endpoint.
        
        Args:
            structured (bool): If True, request structured menu data with modifier mappings
        
        Returns:
            Dict containing menu items and metadata. Always includes:
            - menu_items: List of menu item strings for display
            - menu_items_structured: Dict mapping item_id to {name, price, valid_modifiers: [...]}
        """
        if not self.base_url:
            logger.error("Base URL is not set")
            return {
                'success': False,
                'error': 'Base URL is not configured',
                'menu_items': ["Menu temporarily unavailable"],
                'menu_items_structured': {}
            }
        
        try:
            params = {'structured': 'true'} if structured else {}
            params = self._get_params_with_merchant(params)
            response = self.session.get(f"{self.base_url}/api/clover/menu", params=params, timeout=30)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            logger.error(f"Error fetching menu: {e}")
            return {
                'success': False,
                'error': str(e),
                'menu_items': ["Menu temporarily unavailable"],
                'menu_items_structured': {}
            }
        except Exception as e:
            logger.error(f"Unexpected error fetching menu: {e}")
            return {
                'success': False,
                'error': str(e),
                'menu_items': ["Menu temporarily unavailable"],
                'menu_items_structured': {}
            }
    
    def validate_modifiers_for_item(self, item_id: str, requested_modifiers: List[Dict], menu_structured: Dict) -> Dict[str, Any]:
        """
        Validate that requested modifiers are valid for a given menu item.
        
        Args:
            item_id (str): The menu item ID
            requested_modifiers (List[Dict]): List of modifier dicts with 'id' and/or 'name'
            menu_structured (Dict): Structured menu data from get_menu()
            
        Returns:
            Dict containing:
            - valid (bool): Whether all modifiers are valid
            - valid_modifiers (List): List of validated modifier objects with correct IDs/prices
            - invalid_modifiers (List): List of invalid modifier names
            - suggestions (List): Suggested alternatives for invalid modifiers
            - error (str): Error message if any
        """
        if not menu_structured:
            return {
                'valid': False,
                'valid_modifiers': [],
                'invalid_modifiers': [],
                'suggestions': [],
                'error': 'Menu data not available for validation'
            }
        
        item_data = menu_structured.get(item_id)
        if not item_data:
            return {
                'valid': False,
                'valid_modifiers': [],
                'invalid_modifiers': [],
                'suggestions': [],
                'error': f'Item {item_id} not found in menu'
            }
        
        available_modifiers = item_data.get('valid_modifiers', [])
        
        # Build lookup maps for fast matching
        modifier_by_id = {mod['id']: mod for mod in available_modifiers}
        modifier_by_name_lower = {mod['name'].lower(): mod for mod in available_modifiers}
        
        valid_modifiers = []
        invalid_modifiers = []
        suggestions = []
        
        for requested_mod in requested_modifiers:
            mod_id = requested_mod.get('id')
            mod_name = requested_mod.get('name', '')
            mod_name_lower = mod_name.lower() if mod_name else ''
            
            matched_modifier = None
            
            # Try to match by ID first
            if mod_id and mod_id in modifier_by_id:
                matched_modifier = modifier_by_id[mod_id]
            # Then try exact name match (case-insensitive)
            elif mod_name_lower in modifier_by_name_lower:
                matched_modifier = modifier_by_name_lower[mod_name_lower]
            # Try partial name match
            else:
                for available_mod in available_modifiers:
                    if mod_name_lower in available_mod['name'].lower() or available_mod['name'].lower() in mod_name_lower:
                        matched_modifier = available_mod
                        break
            
            if matched_modifier:
                # Return the validated modifier with correct ID, name, price, and group_id
                valid_modifiers.append({
                    'id': matched_modifier['id'],
                    'name': matched_modifier['name'],
                    'price': matched_modifier['price'],
                    'modifier_group_id': matched_modifier['group_id'],
                    'quantity': requested_mod.get('quantity', 1)
                })
            else:
                invalid_modifiers.append(mod_name or mod_id or 'Unknown modifier')
                # Suggest similar modifiers from the same item
                if available_modifiers:
                    suggestion_names = [m['name'] for m in available_modifiers[:5]]  # Limit suggestions
                    suggestions.append({
                        'requested': mod_name or mod_id,
                        'available': suggestion_names
                    })
        
        return {
            'valid': len(invalid_modifiers) == 0,
            'valid_modifiers': valid_modifiers,
            'invalid_modifiers': invalid_modifiers,
            'suggestions': suggestions,
            'item_name': item_data.get('name', 'Unknown'),
            'available_modifiers': [m['name'] for m in available_modifiers],
            'error': None
        }
    
    def get_modifier_groups(self) -> Dict[str, Any]:
        """
        Get all modifier groups from the Flask app endpoint.
        
        Returns:
            Dict containing modifier groups and metadata
        """
        if not self.base_url:
            logger.error("Base URL is not set")
            return {
                'success': False,
                'error': 'Base URL is not configured',
                'modifier_groups': {}
            }
        
        try:
            params = self._get_params_with_merchant()
            response = self.session.get(f"{self.base_url}/api/clover/modifier_groups", params=params, timeout=30)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            logger.error(f"Error fetching modifier groups: {e}")
            return {
                'success': False,
                'error': str(e),
                'modifier_groups': {}
            }
    
    def get_modifier_groups_for_item(self, item_id: str) -> Dict[str, Any]:
        """
        Get modifier groups for a specific item from the Flask app endpoint.
        
        Args:
            item_id (str): The item ID to fetch modifier groups for
            
        Returns:
            Dict containing modifier groups for the item
        """
        if not self.base_url:
            logger.error("Base URL is not set")
            return {
                'success': False,
                'error': 'Base URL is not configured',
                'modifier_groups': []
            }
        
        try:
            params = self._get_params_with_merchant()
            response = self.session.get(f"{self.base_url}/api/clover/modifier_groups/{item_id}", params=params, timeout=30)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            logger.error(f"Error fetching modifier groups for item {item_id}: {e}")
            return {
                'success': False,
                'error': str(e),
                'modifier_groups': []
            }
    
    def create_order(self, customer_name: str, customer_phone: str, order_items: List[Dict[str, Any]], order_note: str = None) -> Dict[str, Any]:
        """
        Create an order through the Flask app endpoint.
        
        Args:
            customer_name (str): Customer's name
            customer_phone (str): Customer's phone number
            order_items (List[Dict]): List of order items with modifiers
            order_note (str): Optional dietary restrictions or allergies to attach to the order
            
        Returns:
            Dict containing order result and metadata
        """
        if not self.base_url:
            logger.error("Base URL is not set")
            return {
                'success': False,
                'error': 'Base URL is not configured'
            }
        
        try:
            order_data = {
                'customer_name': customer_name,
                'customer_phone': customer_phone,
                'order_items': order_items
            }
            if order_note:
                order_data['order_note'] = order_note
            
            # Include merchant_id in the order data if set
            if self._merchant_id:
                order_data['merchant_id'] = self._merchant_id
                logger.info(f"Including merchant_id in order request: {self._merchant_id}")
            else:
                logger.warning("No merchant_id set on clover_client - order will use default merchant lookup!")
            
            response = self.session.post(f"{self.base_url}/api/clover/orders", json=order_data, timeout=30)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            logger.error(f"Error creating order: {e}")
            return {
                'success': False,
                'error': str(e)
            }
    
    def get_modifier_group_for_modifier(self, modifier_id: str) -> Optional[str]:
        """
        Get the modifier group ID for a given modifier ID.
        This is a helper method that fetches all modifier groups and searches for the modifier.
        
        Args:
            modifier_id (str): The modifier ID to find the group for
            
        Returns:
            Optional[str]: The modifier group ID if found, None otherwise
        """
        try:
            modifier_groups_response = self.get_modifier_groups()
            if not modifier_groups_response.get('success'):
                logger.error(f"Failed to fetch modifier groups: {modifier_groups_response.get('error')}")
                return None
            
            modifier_groups = modifier_groups_response.get('modifier_groups', {})
            
            for group_id, group_data in modifier_groups.items():
                modifiers = group_data.get('modifiers', [])
                for modifier in modifiers:
                    if modifier.get('id') == modifier_id:
                        return group_id
            
            return None
            
        except Exception as e:
            logger.error(f"Error getting modifier group for modifier {modifier_id}: {e}")
            return None
    
    def is_connected(self) -> bool:
        """
        Check if the client can connect to the Clover API server.
        
        Returns:
            bool: True if connection is successful, False otherwise
        """
        try:
            response = self.session.get(f"{self.base_url}/health", timeout=5)
            return response.status_code == 200
        except:
            return False
    
    def get_tax_rates(self) -> Dict[str, Any]:
        """
        Get merchant tax rates from Clover API.
        
        Returns:
            Dict containing:
                - success (bool): Whether the request was successful
                - tax_rates (list): List of tax rate objects
                - default_rate (float): Default tax rate as percentage (e.g., 5.0 for 5%)
                - error (str): Error message if request failed
        """
        try:
            params = self._get_params_with_merchant()
            response = self.session.get(f"{self.base_url}/api/clover/tax_rates", params=params, timeout=10)
            
            if response.status_code == 200:
                data = response.json()
                logger.info(f"Successfully fetched tax rates")
                return data
            else:
                error_msg = f"Failed to fetch tax rates: {response.status_code}"
                logger.error(error_msg)
                return {
                    'success': False,
                    'error': error_msg,
                    'tax_rates': [],
                    'default_rate': 8.0  # Fallback to 8%
                }
                
        except requests.RequestException as e:
            error_msg = f"Error fetching tax rates: {str(e)}"
            logger.error(error_msg)
            return {
                'success': False,
                'error': error_msg,
                'tax_rates': [],
                'default_rate': 8.0  # Fallback to 8%
            }
    
    def get_status(self) -> Dict[str, Any]:
        """
        Get the current status of the client and connection.
        
        Returns:
            Dict containing client status information
        """
        return {
            'base_url': self.base_url,
            'connected': self.is_connected(),
            'session_active': hasattr(self.session, 'headers')
        }
    
    def get_auth_status(self) -> Dict[str, Any]:
        """
        Get the current OAuth authentication status including token expiration details.
        
        Returns:
            Dict containing auth status with token expiration information:
            - status: 'authenticated', 'expired', 'access_token_expired', or 'unauthenticated'
            - access_token_expired: bool
            - refresh_token_expired: bool
            - access_token_expires_in_seconds: int (negative if expired)
            - refresh_token_expires_in_seconds: int (negative if expired)
            - action_required: str or None
        """
        try:
            logger.debug("Fetching auth status from Flask app API endpoint...")
            params = self._get_params_with_merchant()
            response = self.session.get(f"{self.base_url}/api/clover/auth_status", params=params, timeout=10)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.Timeout:
            logger.error("Timeout fetching auth status from Flask app.")
            return {'success': False, 'error': 'Request timed out', 'status': 'unknown'}
        except requests.exceptions.RequestException as e:
            logger.error(f"Error fetching auth status from Flask app: {e}")
            return {'success': False, 'error': str(e), 'status': 'unknown'}
    
    def update_base_url(self, new_base_url: str) -> bool:
        """
        Update the base URL and test the connection.
        
        Args:
            new_base_url (str): New base URL to use
            
        Returns:
            bool: True if the new URL is valid and connection successful
        """
        if not new_base_url:
            logger.error("Cannot update to empty base URL")
            return False
        
        old_base_url = self.base_url
        self.base_url = new_base_url.rstrip('/')
        
        if self.is_connected():
            logger.info(f"Successfully updated base URL from {old_base_url} to {self.base_url}")
            return True
        else:
            logger.warning(f"New base URL {self.base_url} is not accessible, reverting to {old_base_url}")
            self.base_url = old_base_url
            return False

# Global client instance - will use CLOVER_API_BASE_URL environment variable
clover_client = None

def initialize_clover_client():
    """Initialize the global Clover API client with error handling."""
    global clover_client
    try:
        clover_client = CloverAPIClient()
        logger.debug("Global Clover API client initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize Clover API client: {e}")
        # Create a fallback client with default settings
        try:
            clover_client = CloverAPIClient("http://127.0.0.1:5001")
            logger.debug("Fallback Clover API client initialized with 127.0.0.1:5001")
        except Exception as fallback_error:
            logger.error(f"Failed to initialize fallback client: {fallback_error}")
            clover_client = None

# Initialize the client
initialize_clover_client()

def get_clover_client() -> CloverAPIClient:
    """
    Get the global Clover API client instance.
    
    Returns:
        CloverAPIClient: The global client instance
        
    Raises:
        RuntimeError: If the client has not been initialized
    """
    if clover_client is None:
        # Try to reinitialize
        initialize_clover_client()
        if clover_client is None:
            raise RuntimeError("Clover API client has not been initialized and fallback initialization failed")
    
    return clover_client

def is_clover_client_available() -> bool:
    """
    Check if the Clover API client is available and initialized.
    
    Returns:
        bool: True if client is available, False otherwise
    """
    return clover_client is not None

def get_clover_api_config() -> Dict[str, Any]:
    """
    Get the current Clover API configuration information.
    
    Returns:
        Dict containing configuration details
    """
    config = {
        'CLOVER_API_BASE_URL': os.getenv("CLOVER_API_BASE_URL"),
        'default_base_url': "http://127.0.0.1:5001",
        'client_available': is_clover_client_available(),
        'environment': 'Production' if os.getenv("RAILWAY_ENVIRONMENT") is not None else 'Development'
    }
    
    if clover_client:
        config.update(clover_client.get_status())
    
    return config 