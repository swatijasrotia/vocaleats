from dotenv import load_dotenv
# Load environment variables first, before any other imports
import os
# Use JSON structured logging to include user_transcript in logs
# This must be set BEFORE importing livekit modules
# os.environ["LIVEKIT_AGENTS_LOG_STYLE"] = "pretty"  # Disabled - use JSON for transcript visibility
# os.environ["LIVEKIT_LOG_PRETTY"] = "true"  # Disabled - use JSON for transcript visibility

from supabase import create_client
from livekit import agents,api
from typing import Annotated, Optional, List, Literal
from pydantic import BaseModel, Field
from livekit.agents import MetricsCollectedEvent, RoomInputOptions, AutoSubscribe
from livekit.agents import AgentSession, Agent, AudioConfig, BackgroundAudioPlayer,BuiltinAudioClip
from livekit.agents import function_tool, RunContext, ToolError
from livekit.agents import metrics  # Add metrics import
from supabase import create_client, Client
import logging
from livekit.plugins import (
    openai,
    deepgram,
    silero,
    cartesia
)
import inspect
#from dataclasses import dataclass
from livekit.rtc import AudioProcessingModule
# Turn detector imports removed - using VAD-based turn detection instead
#from livekit.plugins.turn_detector.multilingual import MultilingualModel
#from livekit.plugins.turn_detector.english import EnglishModel  # Commented out - causes IPC timeout on Windows
import requests 
from prompt import PROMPT
import asyncio
from livekit import rtc
from livekit.protocol import sip as proto_sip
from livekit.api import RoomParticipantIdentity
#from livekit.rtc import noise_cancellation
import time
import random
# SIP trunks are managed manually - see sip_trunk_manager.py for CLI tools
from config.database import DatabaseConfig
import json
from datetime import datetime
from difflib import SequenceMatcher
from twilio.rest import Client as TwilioClient

# Configure logging with environment variable control
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
log_level = getattr(logging, LOG_LEVEL, logging.INFO)

# Custom formatter that includes extra fields like user_transcript
class TranscriptFormatter(logging.Formatter):
    """Custom formatter that includes user_transcript if present in the log record."""
    def format(self, record):
        # Check if this is a transcript log with extra fields
        if hasattr(record, 'user_transcript'):
            # Include the transcript in the message
            record.msg = f"{record.msg} | transcript: \"{record.user_transcript}\""
        if hasattr(record, 'language'):
            record.msg = f"{record.msg} | lang: {record.language}"
        return super().format(record)

# Set up logging with custom formatter
logging.basicConfig(
    level=log_level,
    format='%(asctime)s - %(levelname)s - %(name)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# Apply custom formatter to root logger handlers
for handler in logging.root.handlers:
    handler.setFormatter(TranscriptFormatter('%(asctime)s - %(levelname)s - %(name)s - %(message)s', '%Y-%m-%d %H:%M:%S'))

logger = logging.getLogger(__name__)
logger.info(f"Voice Agent logging level set to: {LOG_LEVEL}")

# Fine-tune specific loggers
loggers_to_configure = [
    'asyncio',
    'urllib3.connectionpool', 
    'livekit.plugins.turn_detector',
    'livekit.agents',
    'livekit.rtc',
    'livekit.plugins.deepgram',  # STT (Deepgram)
    'deepgram'  # Additional Deepgram logger if needed
]

for logger_name in loggers_to_configure:
    logging.getLogger(logger_name).setLevel(log_level)

# Always silence low-level HTTP/2 and connection debug logs (prevents verbose header encoding logs)
for noisy_logger in [
    'httpx', 'httpcore', 'httpcore.http2', 'httpcore.connection',
    'h2', 'h2.connection', 'h2.events', 'h2.stream', 'h2.config',
    'hpack', 'hpack.hpack', 'hpack.table', 'hpack.struct',
    'urllib3', 'urllib3.connectionpool', 'urllib3.util.retry',
    'asyncio', 'websockets', 'aiohttp',
    'openai', 'openai._base_client',  # Suppress verbose OpenAI client logs
]:
    logging.getLogger(noisy_logger).setLevel(logging.WARNING)

load_dotenv()

# Initialize database configuration
db_config = DatabaseConfig()

# Initialize Twilio client for SMS
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
twilio_client = None
if TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN:
    try:
        twilio_client = TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        logger.info("Twilio client initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize Twilio client: {e}")
else:
    logger.warning("Twilio credentials not found - SMS features will be disabled")


def send_order_confirmation_sms(
    to_phone: str,
    from_phone: str,
    customer_name: str,
    order_id: str,
    order_items: list,
    restaurant_name: str = "the restaurant"
) -> bool:
    """
    Send SMS order confirmation to customer (fire-and-forget).
    
    Args:
        to_phone: Customer's phone number (from caller)
        from_phone: Twilio phone number (callee/restaurant number)
        customer_name: Customer's name
        order_id: Clover order ID
        order_items: List of order items with name and quantity
        restaurant_name: Name of the restaurant
    
    Returns:
        bool: True if SMS sent successfully, False otherwise
    """
    if not twilio_client:
        logger.warning("Twilio client not initialized - skipping SMS")
        return False
    
    try:
        # Format phone numbers to E.164 if needed
        to_phone_formatted = to_phone if to_phone.startswith('+') else f"+{to_phone.lstrip('+')}"
        from_phone_formatted = from_phone if from_phone.startswith('+') else f"+{from_phone.lstrip('+')}"
        
        # Build order items summary
        items_summary = []
        for item in order_items:
            qty = item.get('quantity', 1)
            name = item.get('name', 'Unknown item')
            if qty > 1:
                items_summary.append(f"{qty}x {name}")
            else:
                items_summary.append(name)
        
        items_text = ", ".join(items_summary) if items_summary else "your items"
        
        # Compose SMS message
        sms_body = (
            f"Hi {customer_name}! Your order from {restaurant_name} has been confirmed.\n\n"
            f"Order ID: {order_id}\n"
            f"Items: {items_text}\n\n"
            f"Thank you for your order!"
        )
        
        # Send SMS
        message = twilio_client.messages.create(
            body=sms_body,
            from_=from_phone_formatted,
            to=to_phone_formatted
        )
        
        logger.info(f"SMS confirmation sent successfully. SID: {message.sid}, To: {to_phone_formatted}")
        return True
        
    except Exception as e:
        logger.error(f"Failed to send SMS confirmation: {e}")
        return False


def send_order_confirmation_sms_async(
    to_phone: str,
    from_phone: str,
    customer_name: str,
    order_id: str,
    order_items: list,
    restaurant_name: str = "the restaurant"
) -> None:
    """
    Fire-and-forget SMS sending using asyncio.
    Runs SMS sending in background without blocking the main flow.
    """
    import threading
    
    def _send_sms():
        send_order_confirmation_sms(
            to_phone=to_phone,
            from_phone=from_phone,
            customer_name=customer_name,
            order_id=order_id,
            order_items=order_items,
            restaurant_name=restaurant_name
        )
    
    # Run in background thread (fire-and-forget)
    thread = threading.Thread(target=_send_sms, daemon=True)
    thread.start()
    logger.info(f"SMS confirmation queued for {to_phone} (fire-and-forget)")


# Import Clover API client (auto-initializes on import)
from clover_api_client import get_clover_client

# Default voice agent configuration
DEFAULT_VOICE_DATA = {
    "voice_id": "78ab82d5-25be-4f7d-82b3-7ad64e5b85b2",
    "greeting_message": "Hello, how can I help you today?",
    "closing_message": "Thank you for calling. Have a great day!",
    "fallback_number": None,
    "agent_prompt": None
}

# Default ROLE and RESTAURANT INFORMATION sections (fallback)
DEFAULT_ROLE_PART = """ROLE: You are Luna, a quick responding, cheerful, friendly, warm and professional AI-powered voice agent for Little Pisces Taiyaki & Soft Serve. 
You are expert in Japanese dessert service and helping guests order taiyaki, soft serve, and drinks with ease, assisting customers with taking orders, answering menu questions, managing reservations, and providing excellent customer service..
Also let the customer know this call is being recorded for quality assurance purposes."""

DEFAULT_RESTAURANT_INFO_PART = """RESTAURANT INFORMATION:
- We are a Japanese dessert restaurant offering unique taiyaki, soft serve, and drinks
- Our specialty is taiyaki, soft serve, and street food
- Hours: Monday-Sunday 11am-10pm
- We accept reservations up to 30 days in advance
- We offer free parking in our restaurant lot"""

def parse_agent_prompt(agent_prompt: str) -> dict:
    """
    Parse agent_prompt string to extract ROLE and RESTAURANT INFORMATION sections.
    
    Expected format in database:
    ROLE: [role description]
    
    RESTAURANT INFORMATION:
    - [info line 1]
    - [info line 2]
    ...
    
    Args:
        agent_prompt (str): The raw agent prompt text from database
    
    Returns:
        dict: Dictionary with 'role_part' and 'restaurant_info_part' keys
    """
    if not agent_prompt or not agent_prompt.strip():
        logger.warning("Empty or None agent_prompt, using default fallbacks")
        return {
            'role_part': DEFAULT_ROLE_PART,
            'restaurant_info_part': DEFAULT_RESTAURANT_INFO_PART
        }
    
    try:
        # Split the prompt into lines for processing
        lines = agent_prompt.strip().split('\n')
        
        role_lines = []
        restaurant_info_lines = []
        current_section = None
        
        for line in lines:
            line_stripped = line.strip()
            
            # Detect section headers
            if line_stripped.startswith('ROLE:'):
                current_section = 'role'
                role_lines.append(line)  # Include the header
            elif line_stripped.startswith('RESTAURANT INFORMATION:'):
                current_section = 'restaurant_info'
                restaurant_info_lines.append(line)  # Include the header
            elif current_section == 'role' and line_stripped:
                # Add to role section if not empty
                role_lines.append(line)
            elif current_section == 'restaurant_info' and line_stripped:
                # Add to restaurant info section if not empty
                restaurant_info_lines.append(line)
            elif not line_stripped and current_section:
                # Empty line might indicate section end, but we'll be lenient
                # and just stop collecting for current section
                if current_section == 'role' and not restaurant_info_lines:
                    # If we haven't started restaurant info yet, keep going
                    continue
        
        # Join lines back together
        role_part = '\n'.join(role_lines).strip() if role_lines else DEFAULT_ROLE_PART
        restaurant_info_part = '\n'.join(restaurant_info_lines).strip() if restaurant_info_lines else DEFAULT_RESTAURANT_INFO_PART
        
        # Fallback to defaults if parsing resulted in empty sections
        if not role_part:
            logger.warning("Role part is empty after parsing, using default")
            role_part = DEFAULT_ROLE_PART
        
        if not restaurant_info_part:
            logger.warning("Restaurant info part is empty after parsing, using default")
            restaurant_info_part = DEFAULT_RESTAURANT_INFO_PART
        
        logger.info("Successfully parsed agent_prompt into ROLE and RESTAURANT INFORMATION sections")
        return {
            'role_part': role_part,
            'restaurant_info_part': restaurant_info_part
        }
        
    except Exception as e:
        logger.error(f"Error parsing agent_prompt: {e}")
        logger.warning("Using default ROLE and RESTAURANT INFORMATION sections")
        return {
            'role_part': DEFAULT_ROLE_PART,
            'restaurant_info_part': DEFAULT_RESTAURANT_INFO_PART
        }

def extract_livekit_call_info(ctx, info_type: str = 'callee') -> Optional[str]:
    """
    Extract SIP call information from LiveKit SIP participant attributes.
    
    Args:
        ctx: LiveKit job context
        info_type (str): Type of information to extract:
            - 'callee': Extract callee phone number (sip.trunkPhoneNumber, to, callee)
            - 'caller': Extract caller phone number (sip.phoneNumber, from, caller)
            - 'all': Return dict with all available SIP attributes
            - 'identity': Extract the participant's identity string
    
    Returns:
        Optional[str] or dict: Extracted information based on info_type
    """
    try:
        if not ctx or not hasattr(ctx, 'room') or not ctx.room:
            return None
        
        # Extract SIP participant attributes
        if hasattr(ctx.room, 'remote_participants'):
            for participant_id, participant in ctx.room.remote_participants.items():
                # Check if this is a SIP participant
                if (participant.identity and 
                    (participant.identity.startswith('sip_') or 
                     'sip' in participant.identity.lower() or
                     any(char.isdigit() for char in participant.identity))):
                    
                    if info_type == 'identity':
                        logger.info(f"Extracted SIP participant identity: {participant.identity}")
                        return participant.identity
                    
                    # Extract SIP-specific information from attributes
                    if hasattr(participant, 'attributes') and participant.attributes:
                        attributes = participant.attributes
                        logger.info(f"SIP participant attributes: {attributes}")
                        
                        if info_type == 'callee':
                            # Extract callee phone number (sip.trunkPhoneNumber)
                            callee_number = attributes.get('sip.trunkPhoneNumber') or attributes.get('to') or attributes.get('callee')
                            if callee_number:
                                logger.info(f"Extracted callee phone number: {callee_number}")
                                return callee_number
                                
                        elif info_type == 'caller':
                            # Extract caller phone number (sip.phoneNumber)
                            caller_number = attributes.get('sip.phoneNumber') or attributes.get('from') or attributes.get('caller')
                            if caller_number:
                                logger.info(f"Extracted caller phone number: {caller_number}")
                                return caller_number
                                
                        elif info_type == 'all':
                            # Return all SIP attributes
                            return attributes
        
        logger.warning(f"No {info_type} information found in SIP participant attributes")
        return None
        
    except Exception as e:
        logger.error(f"Error extracting SIP call information ({info_type}): {e}")
        return None

async def get_voice_agent_data(ctx: agents.JobContext = None) -> dict:
    """
    Fetch voice agent data from database configuration.
    
    Args:
        job_context: LiveKit job context containing call information
    
    Returns:
        dict: Voice agent data including voice_id, greeting_message, closing_message, 
              fallback_number, role_part, restaurant_info_part, merchant_id, or default data if query fails
    """
    
    # Retry mechanism for extracting callee phone number (SIP participant may not be ready immediately)
    inbound_phone_number = None
    max_retries = 3
    
    for attempt in range(max_retries):
        inbound_phone_number = extract_livekit_call_info(ctx, 'callee') if ctx else None
        if inbound_phone_number:
            logger.info(f"Successfully extracted callee phone number on attempt {attempt + 1}: {inbound_phone_number}")
            break
        else:
            if attempt < max_retries - 1:
                logger.warning(f"Could not extract callee phone number (attempt {attempt + 1}/{max_retries}), retrying in 0.5s...")
                await asyncio.sleep(0.5)
            else:
                logger.error(f"Failed to extract callee phone number after {max_retries} attempts")
    
    try:
        voice_data = db_config.get_voice_agent_data(phone_number=inbound_phone_number)
        if voice_data is None:
            logger.warning(f"Database returned None for phone {inbound_phone_number}, using default voice data")
            voice_data = {
                "voice_id": "78ab82d5-25be-4f7d-82b3-7ad64e5b85b2",
                "greeting_message": "Hello, how can I help you today?",
                "closing_message": "Thank you for calling. Have a great day!",
                "fallback_number": None,
                "agent_prompt": None,
                "merchant_id": None,
                "restaurant_name": None
            }
        
        # Log merchant_id status
        merchant_id = voice_data.get('merchant_id')
        if merchant_id:
            logger.info(f"✅ Retrieved merchant_id: {merchant_id} for phone: {inbound_phone_number}")
        else:
            logger.warning(f"⚠️ No merchant_id found for phone: {inbound_phone_number}")
        
        # Parse agent_prompt to extract ROLE and RESTAURANT INFORMATION sections
        agent_prompt = voice_data.get('agent_prompt')
        parsed_sections = parse_agent_prompt(agent_prompt)
        
        # Add parsed sections to voice_data
        voice_data['role_part'] = parsed_sections['role_part']
        voice_data['restaurant_info_part'] = parsed_sections['restaurant_info_part']
        
        logger.info("Voice agent data fetched and parsed successfully")
        return voice_data
        
    except Exception as e:
        logger.error(f"Error fetching voice agent data from database: {e}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        # Return default data with parsed sections
        return {
            "voice_id": "78ab82d5-25be-4f7d-82b3-7ad64e5b85b2",
            "greeting_message": "Hello, how can I help you today?",
            "closing_message": "Thank you for calling. Have a great day!",
            "fallback_number": None,
            "agent_prompt": None,
            "role_part": DEFAULT_ROLE_PART,
            "restaurant_info_part": DEFAULT_RESTAURANT_INFO_PART,
            "merchant_id": None
        }


# Define JSON schema for modifiers and order items
MODIFIER_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "Modifier ID"},
        "name": {"type": "string", "description": "Modifier name"},
        "price": {"type": "integer", "description": "Price in cents", "default": 0},
        "quantity": {"type": "integer", "description": "Quantity of this modifier", "default": 1},
        "modifier_group_id": {"type": "string", "description": "Modifier group ID", "nullable": True}
    },
    "required": ["id", "name"]
}

ORDER_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "Item ID"},
        "quantity": {"type": "integer", "description": "Quantity of this item", "default": 1},
        "name": {"type": "string", "description": "Item name"},
        "note": {"type": "string", "description": "Special instructions for this item", "nullable": True},
        "price": {"type": "integer", "description": "Price in cents"},
        "modifiers": {
            "type": "array",
            "items": MODIFIER_SCHEMA,
            "description": "List of modifiers for this item",
            "nullable": True
        }
    },
    "required": ["id", "name", "price"]
}

class UserData:
    """Store user data and state for the phone assistant."""
    def __init__(self):
        self.livekit_api: Optional[api.LiveKitAPI] = None
        self.ctx: Optional[agents.JobContext] = None
        self.order_confirmed: bool = False
        self.agent_instance: Optional[object] = None
        self.price_confirmed: bool = False  # Price confirmation flag
        self.validated_order_items: Optional[List[dict]] = None  # Pre-validated order items with corrected modifiers
        self.pending_item_confirmations: Optional[List[dict]] = None  # Items needing user confirmation (fuzzy matches)
        self.matched_items_so_far: Optional[List[dict]] = None  # Items already confirmed during fuzzy matching
        self.price_confirmation_in_progress: bool = False  # Prevents duplicate price confirmations
        self.last_confirmed_item_count: int = 0  # Track how many items were in last confirmation
        self.awaiting_price_confirmation_response: bool = False  # True after price announced, waiting for yes/no
        self.last_price_confirmation_time: float = 0  # Timestamp of last price confirmation
        self.last_confirmed_item_signature: tuple = None  # Sorted-tuple signature of items from last confirmation
        self.items_collected_count: int = 0  # Track how many items have been acknowledged by agent
        self.anything_else_asked: bool = False  # True after agent has asked "Anything else?"
        self.collected_order_items: List[dict] = []  # Server-side tracking of all items added to order

RunContext_T = RunContext[UserData]



# Get Clover API client instance
clover_client = get_clover_client()

def validate_order_items_with_menu(order_items: List[dict], menu_items: List[str], menu_structured: dict = None) -> dict:
    """
    Validate that all order items exist in the provided menu.
    Uses menu_structured (ID-keyed dict) when available, falls back to menu_items list.
    
    Args:
        order_items: List of order items with their IDs and details
        menu_items: List of menu item name strings (for fallback validation by name)
        menu_structured: Optional structured menu dict {item_id: {name, price, ...}}
        
    Returns:
        Dict with validation results: {'valid': bool, 'invalid_items': list, 'error': str}
    """
    try:
        # Check if menu is available
        if not menu_items or menu_items == ["Menu temporarily unavailable"]:
            if not menu_structured:
                logger.warning("Menu is not available for validation")
                return {
                    'valid': False,
                    'invalid_items': [],
                    'error': 'Unable to validate items - menu temporarily unavailable'
                }
        
        # Build valid item lookup from structured menu (preferred) or menu_items list
        valid_item_ids = set()
        valid_item_names_lower = set()
        
        if menu_structured:
            # Use structured menu for ID validation
            valid_item_ids = set(menu_structured.keys())
            valid_item_names_lower = {item['name'].lower() for item in menu_structured.values()}
            logger.info(f"Using structured menu: {len(valid_item_ids)} valid item IDs")
        else:
            # Fallback: Extract names from menu_items list (name-only format)
            for menu_item_str in menu_items:
                # Handle both old "Item ID: ..." format and new name-only format
                if menu_item_str.startswith("Item ID: "):
                    try:
                        item_id = menu_item_str.split("Item ID: ")[1].split(",")[0].strip()
                        valid_item_ids.add(item_id)
                    except (IndexError, AttributeError):
                        pass
                else:
                    # New format: just the item name (possibly with "(customizable)" suffix)
                    name = menu_item_str.replace(" (customizable)", "").strip()
                    valid_item_names_lower.add(name.lower())
            logger.info(f"Using menu items list: {len(valid_item_names_lower)} valid item names")
        
        # Check each order item and separate valid from invalid
        invalid_items = []
        valid_items = []
        
        for item in order_items:
            item_id = item.get('id')
            item_name = item.get('name', 'Unknown')
            
            # Validate by ID if available, otherwise by name
            is_valid = False
            
            if item_id and valid_item_ids:
                is_valid = item_id in valid_item_ids
            
            if not is_valid and valid_item_names_lower:
                is_valid = item_name.lower() in valid_item_names_lower
            
            if is_valid:
                valid_items.append(item)
            else:
                invalid_items.append({
                    'name': item_name,
                    'id': item_id,
                    'reason': 'Item not found in menu'
                })
        
        if invalid_items:
            logger.warning(f"Found {len(invalid_items)} invalid items in order")
            for invalid_item in invalid_items:
                logger.warning(f"Invalid item: {invalid_item}")
            
            return {
                'valid': False,
                'invalid_items': invalid_items,
                'valid_items': valid_items,
                'error': f"Found {len(invalid_items)} invalid menu items"
            }
        
        logger.info("All order items validated successfully")
        return {
            'valid': True,
            'invalid_items': [],
            'valid_items': valid_items,
            'error': None
        }
        
    except Exception as e:
        logger.error(f"Error during order validation: {e}")
        return {
            'valid': False,
            'invalid_items': [],
            'error': f'Validation error: {str(e)}'
        }


def validate_order_with_modifiers(order_items: List[dict], menu_structured: dict) -> dict:
    """
    Validate order items AND their modifiers against the structured menu.
    This ensures modifiers are valid for each specific item.
    
    Args:
        order_items: List of order items with their modifiers
        menu_structured: Structured menu data {item_id: {name, price, valid_modifiers: [...]}}
        
    Returns:
        Dict with validation results including corrected modifiers
    """
    if not menu_structured:
        logger.warning("Structured menu not available for modifier validation")
        return {
            'valid': False,
            'validated_items': [],
            'invalid_items': [],
            'modifier_errors': [],
            'error': 'Structured menu not available for validation'
        }
    
    validated_items = []
    invalid_items = []
    modifier_errors = []
    
    for item in order_items:
        item_id = item.get('id')
        item_name = item.get('name', 'Unknown')
        requested_modifiers = item.get('modifiers', [])
        
        # Check if item exists in menu
        if item_id not in menu_structured:
            invalid_items.append({
                'name': item_name,
                'id': item_id,
                'reason': 'Item not found in menu'
            })
            continue
        
        menu_item = menu_structured[item_id]
        available_modifiers = menu_item.get('valid_modifiers', [])
        
        # If no modifiers requested, item is valid as-is
        if not requested_modifiers:
            validated_items.append(item)
            continue
        
        # Validate each modifier
        valid_modifiers = []
        invalid_modifiers = []
        
        # Build lookup maps for fast matching
        modifier_by_id = {mod['id']: mod for mod in available_modifiers}
        modifier_by_name_lower = {mod['name'].lower(): mod for mod in available_modifiers}
        
        for req_mod in requested_modifiers:
            mod_id = req_mod.get('id')
            mod_name = req_mod.get('name', '')
            mod_name_lower = mod_name.lower() if mod_name else ''
            
            matched_modifier = None
            
            # Try to match by ID first
            if mod_id and mod_id in modifier_by_id:
                matched_modifier = modifier_by_id[mod_id]
            # Then try exact name match (case-insensitive)
            elif mod_name_lower and mod_name_lower in modifier_by_name_lower:
                matched_modifier = modifier_by_name_lower[mod_name_lower]
            # Try partial/fuzzy name match
            else:
                for avail_mod in available_modifiers:
                    avail_name_lower = avail_mod['name'].lower()
                    # Check for partial matches (e.g., "extra cheese" matches "Extra Cheese Topping")
                    if mod_name_lower and (mod_name_lower in avail_name_lower or avail_name_lower in mod_name_lower):
                        matched_modifier = avail_mod
                        break
            
            if matched_modifier:
                # Use the correct modifier data from the menu
                valid_modifiers.append({
                    'id': matched_modifier['id'],
                    'name': matched_modifier['name'],
                    'price': matched_modifier['price'],
                    'modifier_group_id': matched_modifier.get('group_id'),
                    'quantity': req_mod.get('quantity', 1)
                })
            else:
                invalid_modifiers.append({
                    'requested_name': mod_name or mod_id or 'Unknown',
                    'item_name': item_name,
                    'available_options': [m['name'] for m in available_modifiers[:5]]  # Top 5 suggestions
                })
        
        if invalid_modifiers:
            modifier_errors.append({
                'item_name': item_name,
                'item_id': item_id,
                'invalid_modifiers': invalid_modifiers,
                'available_modifiers': [m['name'] for m in available_modifiers]
            })
            
            # If some modifiers are valid, still include the item with valid modifiers only
            if valid_modifiers:
                validated_item = item.copy()
                validated_item['modifiers'] = valid_modifiers
                validated_items.append(validated_item)
                logger.warning(f"Item {item_name}: Some modifiers invalid, keeping {len(valid_modifiers)} valid modifiers")
            else:
                # Item has only invalid modifiers - include item without modifiers
                validated_item = item.copy()
                validated_item['modifiers'] = []
                validated_items.append(validated_item)
                logger.warning(f"Item {item_name}: All modifiers invalid, adding item without modifiers")
        else:
            # All modifiers valid
            validated_item = item.copy()
            validated_item['modifiers'] = valid_modifiers
            validated_items.append(validated_item)
    
    is_valid = len(invalid_items) == 0 and len(modifier_errors) == 0
    
    return {
        'valid': is_valid,
        'validated_items': validated_items,
        'invalid_items': invalid_items,
        'modifier_errors': modifier_errors,
        'error': None if is_valid else 'Some items or modifiers are invalid'
    }


def format_modifier_error_message(modifier_errors: List[dict]) -> str:
    """
    Format modifier validation errors into a natural, helpful message for the customer.
    
    Args:
        modifier_errors: List of modifier error dicts from validate_order_with_modifiers
        
    Returns:
        str: Natural language message explaining the issue and suggesting alternatives
    """
    if not modifier_errors:
        return ""
    
    messages = []
    
    for error in modifier_errors:
        item_name = error.get('item_name', 'the item')
        invalid_mods = error.get('invalid_modifiers', [])
        available_mods = error.get('available_modifiers', [])
        
        for inv_mod in invalid_mods:
            requested = inv_mod.get('requested_name', 'that option')
            suggestions = inv_mod.get('available_options', available_mods[:3])
            
            if suggestions:
                suggestion_str = ', '.join(suggestions[:3])
                messages.append(f"'{requested}' is not available for {item_name}. You can choose from: {suggestion_str}")
            else:
                messages.append(f"'{requested}' is not available for {item_name}. This item has no customization options.")
    
    if len(messages) == 1:
        return messages[0]
    else:
        return " Also, ".join(messages[:2])  # Limit to 2 errors to keep it concise


def calculate_similarity(str1: str, str2: str) -> float:
    """
    Calculate similarity ratio between two strings using SequenceMatcher.
    Also handles common STT transcription errors.
    
    Args:
        str1: First string
        str2: Second string
        
    Returns:
        float: Similarity ratio between 0.0 and 1.0
    """
    if not str1 or not str2:
        return 0.0
    
    # Normalize strings
    s1 = str1.lower().strip()
    s2 = str2.lower().strip()
    
    # Exact match
    if s1 == s2:
        return 1.0
    
    # Check if one contains the other (high similarity for partial matches)
    if s1 in s2 or s2 in s1:
        return 0.85
    
    # Use SequenceMatcher for fuzzy matching
    ratio = SequenceMatcher(None, s1, s2).ratio()
    
    # Boost score if words overlap significantly
    words1 = set(s1.split())
    words2 = set(s2.split())
    if words1 and words2:
        word_overlap = len(words1.intersection(words2)) / max(len(words1), len(words2))
        ratio = max(ratio, word_overlap)
    
    return ratio


def find_best_menu_match(search_term: str, menu_structured: dict, threshold: float = 0.6) -> dict:
    """
    Find the best matching menu item for a potentially misspelled/mistranscribed search term.
    
    Args:
        search_term: The item name to search for (possibly misspelled by STT)
        menu_structured: Structured menu data {item_id: {name, price, ...}}
        threshold: Minimum similarity score to consider a match (0.0-1.0)
        
    Returns:
        Dict with:
        - found (bool): Whether a match was found
        - exact_match (bool): Whether it's an exact match
        - item (dict): The matched item data if found
        - similarity (float): Similarity score
        - needs_confirmation (bool): Whether to confirm with user
        - suggestions (list): Alternative suggestions if no good match
    """
    if not search_term or not menu_structured:
        return {
            'found': False,
            'exact_match': False,
            'item': None,
            'similarity': 0.0,
            'needs_confirmation': False,
            'suggestions': []
        }
    
    search_lower = search_term.lower().strip()
    best_match = None
    best_score = 0.0
    all_matches = []
    
    for item_id, item_data in menu_structured.items():
        item_name = item_data.get('name', '')
        item_name_lower = item_name.lower()
        
        # Calculate similarity
        similarity = calculate_similarity(search_lower, item_name_lower)
        
        # Also check individual words for partial matches
        # This helps with "almond crosso" matching "Almond Croissant"
        search_words = search_lower.split()
        item_words = item_name_lower.split()
        
        # Check if search words are prefixes or close matches to item words
        word_matches = 0
        for sw in search_words:
            for iw in item_words:
                # Check prefix match (e.g., "crosso" starts like "croissant")
                if iw.startswith(sw[:3]) or sw.startswith(iw[:3]):
                    word_matches += 0.3
                # Check similarity of individual words
                word_sim = calculate_similarity(sw, iw)
                if word_sim > 0.7:
                    word_matches += word_sim * 0.5
        
        # Combine scores
        combined_score = max(similarity, word_matches / max(len(search_words), 1))
        
        if combined_score >= threshold:
            all_matches.append({
                'item_id': item_id,
                'item_data': item_data,
                'score': combined_score
            })
        
        if combined_score > best_score:
            best_score = combined_score
            best_match = {
                'item_id': item_id,
                'item_data': item_data,
                'score': combined_score
            }
    
    # Sort all matches by score
    all_matches.sort(key=lambda x: x['score'], reverse=True)
    
    if best_match and best_score >= threshold:
        is_exact = best_score >= 0.95
        needs_confirmation = not is_exact and best_score < 0.85
        
        # Get alternative suggestions (top 3 matches excluding best)
        suggestions = [m['item_data']['name'] for m in all_matches[1:4]]
        
        return {
            'found': True,
            'exact_match': is_exact,
            'item': {
                'id': best_match['item_id'],
                **best_match['item_data']
            },
            'similarity': best_score,
            'needs_confirmation': needs_confirmation,
            'suggestions': suggestions
        }
    
    # No good match found - return suggestions anyway
    suggestions = [m['item_data']['name'] for m in all_matches[:5]] if all_matches else []
    
    # If no fuzzy matches, return some popular items as suggestions
    if not suggestions and menu_structured:
        suggestions = [item['name'] for item in list(menu_structured.values())[:5]]
    
    return {
        'found': False,
        'exact_match': False,
        'item': None,
        'similarity': best_score,
        'needs_confirmation': False,
        'suggestions': suggestions
    }


def validate_and_match_order_items(order_items: List[dict], menu_structured: dict) -> dict:
    """
    Validate order items with fuzzy matching support for STT errors.
    Items that need confirmation will be flagged.
    
    Args:
        order_items: List of order items from the LLM
        menu_structured: Structured menu data
        
    Returns:
        Dict with:
        - valid (bool): Whether all items are valid (or have close matches)
        - matched_items (list): Items with corrected IDs and names
        - needs_confirmation (list): Items that need user confirmation
        - not_found (list): Items with no match
        - error (str): Error message if any
    """
    if not menu_structured:
        return {
            'valid': False,
            'matched_items': [],
            'needs_confirmation': [],
            'not_found': [],
            'error': 'Menu data not available'
        }
    
    matched_items = []
    needs_confirmation = []
    not_found = []
    
    for item in order_items:
        item_id = item.get('id')
        item_name = item.get('name', '')
        
        # First, check if item_id is valid
        if item_id and item_id in menu_structured:
            # Exact ID match - item is valid
            menu_item = menu_structured[item_id]
            matched_item = item.copy()
            matched_item['name'] = menu_item['name']  # Use correct name from menu
            matched_item['price'] = menu_item['price']  # Use correct price
            matched_items.append(matched_item)
            continue
        
        # ID not found or invalid - try fuzzy matching by name
        match_result = find_best_menu_match(item_name, menu_structured)
        
        if match_result['found']:
            matched_item = item.copy()
            matched_item['id'] = match_result['item']['id']
            matched_item['name'] = match_result['item']['name']
            matched_item['price'] = match_result['item']['price']
            matched_item['original_name'] = item_name  # Keep original for reference
            matched_item['similarity'] = match_result['similarity']
            
            if match_result['needs_confirmation']:
                # Close match but not exact - needs confirmation
                needs_confirmation.append({
                    'original': item_name,
                    'matched': match_result['item']['name'],
                    'matched_item': matched_item,
                    'similarity': match_result['similarity'],
                    'alternatives': match_result['suggestions']
                })
            else:
                # High confidence match
                matched_items.append(matched_item)
        else:
            # No match found
            not_found.append({
                'name': item_name,
                'suggestions': match_result['suggestions']
            })
    
    is_valid = len(not_found) == 0 and len(needs_confirmation) == 0
    
    return {
        'valid': is_valid,
        'matched_items': matched_items,
        'needs_confirmation': needs_confirmation,
        'not_found': not_found,
        'error': None if is_valid else 'Some items need confirmation or were not found'
    }


class ModifierItem(BaseModel):
    """Pydantic model for order item modifiers.
    Using extra='forbid' ensures OpenAI-required additionalProperties:false is generated in JSON schema."""
    model_config = {"extra": "forbid"}
    name: str = Field(description="Modifier name (e.g., 'Red Bean', 'Less Sweet')")
    quantity: int = Field(default=1, description="Quantity of this modifier")


@function_tool(
    name="add_item_to_order",
    description=(
        "Add, update, or remove an item from the order. Pass the item NAME (server looks up ID/price). "
        "ALWAYS pass the TOTAL desired quantity (not incremental). "
        "Examples: 2 croissants → quantity=2. Change from 2 to 1 → quantity=1. Remove → quantity=0. "
        "After calling, say 'Got it, anything else?'. "
        "If order was already confirmed, call confirm_order_with_price() again after this."
    )
)
async def add_item_to_order(
    context: RunContext,
    item_name: Annotated[str, Field(description="The item name from the menu (e.g., 'Matcha Latte', 'Taiyaki 2pc')")],
    quantity: Annotated[int, Field(description="TOTAL desired quantity. Pass 0 to remove. Always the full total, not increment.", ge=0)] = 1,
    modifiers: Annotated[Optional[List[ModifierItem]], Field(
        description="Optional modifiers (e.g., fillings, sugar level). Only the name is needed - server validates.",
        default=None
    )] = None
) -> str:
    """Single function for all order item operations: add, update quantity, or remove (quantity=0).
    Server-side lookup of item ID and price from menu_items_structured."""
    
    # GUARD: block all modifications after order is placed
    if getattr(context.userdata, 'order_already_created', False):
        logger.warning(f"add_item_to_order called after order was already created - blocked")
        return "Order has already been sent to the kitchen and cannot be modified."

    # ── LOOK UP ITEM BY NAME ────────────────────────────────────────────────────
    menu_structured: dict = {}
    if hasattr(context.userdata, 'agent_instance') and context.userdata.agent_instance:
        menu_structured = getattr(context.userdata.agent_instance, 'menu_items_structured', {})
    
    if not menu_structured:
        logger.error("add_item_to_order: menu_items_structured not available")
        return "Menu is not available. Please try again in a moment."
    
    # Use fuzzy matching to find the item
    match_result = find_best_menu_match(item_name, menu_structured)
    
    if not match_result['found']:
        suggestions = match_result.get('suggestions', [])[:3]
        if suggestions:
            return f"I couldn't find '{item_name}' on our menu. Did you mean: {', '.join(suggestions)}?"
        return f"I couldn't find '{item_name}' on our menu. Could you please check the item name?"
    
    # Extract matched item details
    matched_item = match_result['item']
    item_id = matched_item['id']
    matched_name = matched_item['name']
    item_price = matched_item['price']
    
    # Log if fuzzy match was used
    if not match_result['exact_match']:
        logger.info(f"add_item_to_order: fuzzy matched '{item_name}' → '{matched_name}' (similarity: {match_result['similarity']:.2f})")
    
    # Use the canonical name from menu
    item_name = matched_name
    # ── END ITEM LOOKUP ─────────────────────────────────────────────────────────

    # Convert ModifierItem Pydantic objects to plain dicts for storage/comparison
    modifiers_list = [{'name': m.name, 'quantity': m.quantity} for m in modifiers] if modifiers else []

    # ── EAGER MODIFIER VALIDATION ───────────────────────────────────────────────
    # Validate and enrich modifiers immediately so we give the customer instant
    # feedback and store correct IDs/prices rather than whatever the LLM guessed.
    if modifiers_list and quantity > 0:
        # Re-use the existing validation logic for a single item
        item_for_validation = {
            'id': item_id,
            'name': item_name,
            'price': item_price,
            'quantity': quantity,
            'modifiers': modifiers_list,
        }
        val = validate_order_with_modifiers([item_for_validation], menu_structured)

        modifier_errors = val.get('modifier_errors', [])
        if modifier_errors:
            # Build a helpful, voice-friendly error message
            error_msg = format_modifier_error_message(modifier_errors)
            logger.warning(f"add_item_to_order: modifier validation failed for '{item_name}': {modifier_errors}")
            return (
                f"MODIFIER_ERROR: {error_msg} "
                "Please tell the customer the valid options and ask them to choose again."
            )

        # All modifiers valid — replace the raw list with enriched menu data
        # (correct IDs, group_ids, prices from the actual menu)
        validated_items = val.get('validated_items', [])
        if validated_items:
            modifiers_list = validated_items[0].get('modifiers', modifiers_list)
            logger.info(
                f"add_item_to_order: modifiers validated and enriched for '{item_name}': "
                f"{[m.get('name') for m in modifiers_list]}"
            )
    # ── END EAGER MODIFIER VALIDATION ───────────────────────────────────────────

    # Initialize collected_order_items if not exists
    if not hasattr(context.userdata, 'collected_order_items') or context.userdata.collected_order_items is None:
        context.userdata.collected_order_items = []

    collected_items = context.userdata.collected_order_items

    # Find existing entry for this item (by ID, ignoring modifiers for now to allow updates)
    # For items WITH modifiers, we match by ID + modifiers combination
    existing_index = None
    for i, existing in enumerate(collected_items):
        if existing.get('id') == item_id:
            # For items with modifiers, require modifier match too
            if modifiers_list or existing.get('modifiers'):
                if existing.get('modifiers', []) == modifiers_list:
                    existing_index = i
                    break
            else:
                existing_index = i
                break

    # --- REMOVE (quantity=0) ---
    if quantity == 0:
        if existing_index is None:
            # Try to find by name for removal (more forgiving)
            for i, existing in enumerate(collected_items):
                if existing.get('name', '').lower() == item_name.lower():
                    existing_index = i
                    item_id = existing.get('id')
                    break
        
        if existing_index is None:
            logger.warning(f"add_item_to_order: asked to remove '{item_name}' but it's not in the order.")
            return (
                f"'{item_name}' is not in the current order, so nothing was removed. "
                f"Current order: {[i.get('name') for i in collected_items]}."
            )
        context.userdata.collected_order_items = [
            item for i, item in enumerate(collected_items) if i != existing_index
        ]
        logger.info(f"Removed '{item_name}' (ID: {item_id}) from order.")
        action_msg = f"Removed {item_name} from the order."

    # --- SET / ADD (quantity > 0) ---
    else:
        if existing_index is not None:
            # Item already exists — SET to the new total quantity
            old_qty = collected_items[existing_index]['quantity']
            context.userdata.collected_order_items[existing_index]['quantity'] = quantity
            context.userdata.collected_order_items[existing_index]['price'] = item_price
            logger.info(f"SET qty for '{item_name}': {old_qty} → {quantity}")
            action_msg = f"Updated {item_name} quantity to {quantity}."
        else:
            # New item — append
            context.userdata.collected_order_items.append({
                'id': item_id,
                'name': item_name,
                'price': item_price,
                'quantity': quantity,
                'modifiers': modifiers_list
            })
            logger.info(f"Added '{item_name}' (ID: {item_id}) qty={quantity} to order.")
            action_msg = f"Added {item_name} (qty {quantity}) to the order."

    # Update count
    context.userdata.items_collected_count = len(context.userdata.collected_order_items)
    total_items = len(context.userdata.collected_order_items)
    current_names = [i.get('name') for i in context.userdata.collected_order_items]
    logger.info(f"Order now has {total_items} item(s): {current_names}")

    # If price was already announced, any change invalidates it — reset so re-confirmation is required
    if getattr(context.userdata, 'awaiting_price_confirmation_response', False) or getattr(context.userdata, 'price_confirmed', False):
        context.userdata.awaiting_price_confirmation_response = False
        context.userdata.price_confirmed = False
        context.userdata.validated_order_items = None
        logger.info("ℹ️ Price confirmation state reset — order changed after price was announced.")
        return (
            f"{action_msg} Order now has {total_items} item(s): {current_names}. "
            "Order changed — call confirm_order_with_price() to announce the updated total."
        )

    # Normal ordering phase response
    return f"{action_msg} Total items in order: {total_items}. Say 'Got it, anything else?' to the customer."


@function_tool(
    name="confirm_order_with_price",
    description="ONLY call when customer EXPLICITLY says they're done ordering ('no', 'that's all', 'nothing else'). This function uses server-side tracked items (added via add_item_to_order) to announce the total and asks 'Is that okay?'. After customer says 'yes'/'okay', YOU must ask for their name. Then call create_order with the name. No need to pass items - the server already has them all tracked."
)
async def confirm_order_with_price(
    context: RunContext,
    customer_confirmed_done: Annotated[bool, Field(
        description="REQUIRED: Must be True. Set to True ONLY if customer explicitly said 'no', 'that's all', 'nothing else', 'I'm done' to 'Anything else?' question. If customer said 'yes', 'um', or was silent, this must be False and you should NOT call this function yet."
    )]
) -> str:
    """Calculate and confirm total price with customer before order creation. Uses server-side tracked items. Also validates modifiers."""
    logger.info("=" * 60)
    logger.info("CONFIRM_ORDER_WITH_PRICE FUNCTION CALLED")
    logger.info("=" * 60)
    logger.info(f"customer_confirmed_done={customer_confirmed_done}")

    # SERVER-SIDE ITEM TRACKING: Always use collected_order_items as the authoritative source
    collected_items = getattr(context.userdata, 'collected_order_items', None) or []
    items_collected_count = getattr(context.userdata, 'items_collected_count', 0)

    logger.info(f"Server-side tracked items ({len(collected_items)}): {[item.get('name') for item in collected_items]}")

    # ERROR: No items tracked server-side - add_item_to_order was not called
    if not collected_items:
        logger.error("❌ No items tracked server-side. add_item_to_order was not called for any item!")
        return (
            "ERROR: No items have been tracked for this order. "
            "You must call add_item_to_order() for each item the customer ordered before calling this function. "
            "Please add the items first using add_item_to_order(), then call confirm_order_with_price() again."
        )

    # Use server-side tracked items as the authoritative order list
    order_items = collected_items
    logger.info(f"✅ Using {len(order_items)} server-side tracked items: {[item.get('name') for item in order_items]}")

    # ADDITIONAL INFO: Log if only 1 item in order
    if len(order_items) == 1:
        logger.info("Order has 1 item (single-item order).")
    
    # CRITICAL GUARD: Reject if customer hasn't explicitly confirmed they're done
    if not customer_confirmed_done:
        logger.warning("❌ REJECTED: customer_confirmed_done is False - customer hasn't said they're done ordering")
        logger.warning("LLM attempted premature price confirmation. Returning error.")
        return "Cannot confirm price yet - customer hasn't explicitly said they're done ordering. Ask 'Anything else?' and wait for customer to say 'no', 'that's all', or 'nothing else' before calling this function. Do NOT call this function until customer explicitly declines more items."
    
    logger.info("✅ customer_confirmed_done=True - customer explicitly said they're done ordering")
    
    # NOTE: Removed the "first item premature guard" because customer_confirmed_done=True 
    # already indicates the agent asked "Anything else?" and customer explicitly declined.
    # The guard at line 949-953 handles the case where customer_confirmed_done=False.
    last_count = getattr(context.userdata, 'last_confirmed_item_count', 0)
    awaiting = getattr(context.userdata, 'awaiting_price_confirmation_response', False)
    
    # GUARD: Prevent price confirmation after order is already created
    if hasattr(context.userdata, 'order_already_created') and context.userdata.order_already_created:
        logger.warning("Order already created in this session - cannot confirm new order")
        return "Order has already been placed. Your order is being prepared."
    
    # GUARD: Prevent duplicate/premature price confirmations
    # Check if we recently confirmed price - prevent rapid-fire calls
    current_time = time.time()
    last_confirmation_time = getattr(context.userdata, 'last_price_confirmation_time', 0)
    time_since_last = current_time - last_confirmation_time

    # Build a SORTED LIST (multiset) signature for the current items.
    # Includes modifier IDs so two identical items with different modifiers
    # (e.g. Banana Biscoff Matcha plain vs Banana Biscoff Matcha+Mango) are NOT treated as duplicates.
    def _make_item_sig(item):
        mod_ids = sorted(m.get('id') or m.get('name', '') for m in item.get('modifiers', []))
        return f"{item.get('id', '')}:{item.get('quantity', 1)}:{','.join(mod_ids)}"

    current_item_signature = tuple(sorted(_make_item_sig(item) for item in order_items))

    last_confirmed_signature = getattr(context.userdata, 'last_confirmed_item_signature', None)

    logger.info(f"⏱️ Time since last confirmation: {time_since_last:.1f}s")
    logger.info(f"📦 Current item signature: {current_item_signature}")
    logger.info(f"📦 Last confirmed signature: {last_confirmed_signature}")

    # If we're awaiting a response to a price confirmation, check if items changed
    if getattr(context.userdata, 'awaiting_price_confirmation_response', False):
        if current_item_signature == last_confirmed_signature:
            # Exactly the same items — true duplicate call, block it
            logger.warning("❌ REJECTED: Already awaiting price confirmation for exact same items. Duplicate call blocked.")
            return "Price already confirmed. Wait for customer response, then call create_order."
        else:
            # Items changed (quantity updated, item added/removed) — allow re-confirmation
            logger.info(f"📝 Items changed since last confirmation — allowing re-confirmation with updated total.")
            context.userdata.awaiting_price_confirmation_response = False
            context.userdata.price_confirmed = False

    # ADDITIONAL GUARD: rapid-fire call within 5 s with identical items → block
    if time_since_last < 5.0 and current_item_signature == last_confirmed_signature:
        logger.warning(f"❌ REJECTED: Same items confirmed {time_since_last:.1f}s ago. Blocking rapid duplicate call.")
        return f"Price was just confirmed {time_since_last:.0f} seconds ago for these items. Wait for customer response. If customer said 'yes', call create_order instead."
    
    try:
        # Filler to cover validation + tax-fetch silence
        _filler = random.choice([
            "Let me calculate your total...",
            "One moment while I add that up for you...",
            "Just a second while I pull up the total...",
        ])
        await context.session.say(_filler, allow_interruptions=False)

        logger.info(f"Confirming order with {len(order_items)} items")
        logger.info(f"Order items received: {order_items}")

        # STEP 1: Validate modifiers BEFORE calculating price
        # Get structured menu from agent instance for modifier validation
        menu_structured = {}
        if hasattr(context.userdata, 'agent_instance') and context.userdata.agent_instance:
            menu_structured = getattr(context.userdata.agent_instance, 'menu_items_structured', {})
            logger.info(f"Retrieved structured menu with {len(menu_structured)} items for modifier validation")
        
        # If no cached structured menu, try to fetch it
        if not menu_structured:
            logger.info("No cached structured menu, fetching from API...")
            try:
                menu_response = clover_client.get_menu(structured=True)
                if menu_response.get('success'):
                    menu_structured = menu_response.get('menu_items_structured', {})
                    logger.info(f"Fetched structured menu with {len(menu_structured)} items")
            except Exception as e:
                logger.warning(f"Could not fetch structured menu: {e}")
        
        # STEP 1A: First, validate and fuzzy-match item names (handles STT errors)
        validated_items = order_items
        
        if menu_structured:
            # Fuzzy match items first (handles "almond crosso" -> "Almond Croissant")
            item_match_result = validate_and_match_order_items(order_items, menu_structured)
            
            # Handle items that need confirmation
            if item_match_result['needs_confirmation']:
                confirmations = item_match_result['needs_confirmation']
                confirm_msgs = []
                for conf in confirmations:
                    original = conf['original']
                    matched = conf['matched']
                    confirm_msgs.append(f"Did you mean {matched} instead of {original}?")
                
                if len(confirm_msgs) == 1:
                    confirm_response = f"Just to make sure I got that right - {confirm_msgs[0]}"
                else:
                    confirm_response = f"Let me confirm a few items: {' And '.join(confirm_msgs)}"
                
                await context.session.generate_reply(instructions=f"Say naturally: {confirm_response}")
                
                # Store the pending confirmations for later
                context.userdata.pending_item_confirmations = confirmations
                context.userdata.matched_items_so_far = item_match_result['matched_items']
                
                return f"Waiting for customer to confirm items: {[c['matched'] for c in confirmations]}"
            
            # Handle items not found
            if item_match_result['not_found']:
                not_found_items = item_match_result['not_found']
                error_msgs = []
                for nf in not_found_items:
                    name = nf['name']
                    suggestions = nf['suggestions'][:3]
                    if suggestions:
                        error_msgs.append(f"I couldn't find '{name}' on our menu. Did you mean {', '.join(suggestions)}?")
                    else:
                        error_msgs.append(f"I couldn't find '{name}' on our menu.")
                
                error_response = " ".join(error_msgs) + " Could you please clarify what you'd like?"
                await context.session.generate_reply(instructions=f"Say naturally: {error_response}")
                return f"Items not found: {[nf['name'] for nf in not_found_items]}"
            
            # All items matched - use the corrected items
            order_items_corrected = item_match_result['matched_items']
            logger.info(f"Item fuzzy matching passed. {len(order_items_corrected)} items matched.")
            
            # STEP 1B: Safety-net modifier validation for the matched items.
            # NOTE: Modifiers are normally already validated+enriched by add_item_to_order (eager validation).
            # This pass handles the rare edge-case where an item was fuzzy-matched (item ID changed
            # during Step 1A) so modifiers need to be re-checked against the corrected item ID,
            # OR where the menu wasn't cached when add_item_to_order was called.
            validation_result = validate_order_with_modifiers(order_items_corrected, menu_structured)
            
            if not validation_result['valid']:
                modifier_errors = validation_result.get('modifier_errors', [])
                invalid_items   = validation_result.get('invalid_items', [])
                
                if modifier_errors:
                    modifier_error_message = format_modifier_error_message(modifier_errors)
                    logger.warning(f"confirm_order_with_price: safety-net modifier check found errors: {modifier_errors}")
                    
                    # Only surface to customer if the modifier IDs look truly wrong
                    # (i.e. the modifier list still contains raw LLM guesses, not menu-enriched data).
                    # Heuristic: if every modifier in every erroring item has no 'modifier_group_id',
                    # it was NOT enriched by add_item_to_order → tell the customer.
                    unenriched_errors = [
                        err for err in modifier_errors
                        if all(
                            not m.get('modifier_group_id')
                            for item in order_items_corrected
                            if item.get('id') == err.get('item_id')
                            for m in item.get('modifiers', [])
                        )
                    ]
                    if unenriched_errors:
                        error_response = f"I noticed an issue with your order. {modifier_error_message} Would you like to update your order with valid options?"
                        await context.session.generate_reply(instructions=f"Say naturally: {error_response}")
                        return f"Modifier validation failed: {modifier_error_message}. Waiting for customer to choose valid options."
                    else:
                        # Modifiers were already enriched in add_item_to_order; log and continue.
                        logger.info("confirm_order_with_price: modifier errors found but modifiers are already enriched — proceeding.")
                
                if invalid_items:
                    invalid_names = [item['name'] for item in invalid_items]
                    error_response = f"I couldn't find these items on our menu: {', '.join(invalid_names)}. Could you please choose from our available menu items?"
                    await context.session.generate_reply(instructions=f"Say naturally: {error_response}")
                    return f"Item validation failed: {', '.join(invalid_names)}"
            
            # Use validated items (with corrected item IDs, names, and modifier IDs/prices)
            validated_items = validation_result.get('validated_items', order_items_corrected)
            logger.info(f"Full validation passed. Using {len(validated_items)} validated items")
        else:
            logger.warning("Structured menu not available - proceeding without validation")
        
        # Store validated items in userdata for create_order to use
        context.userdata.validated_order_items = validated_items
        
        # STEP 2: Calculate price with validated items
        subtotal = 0
        items_summary = []
        
        for item in validated_items:
            qty = item.get('quantity', 1)
            item_price = item.get('price', 0)
            modifier_cost = 0
            
            # Log item details for debugging
            logger.debug(f"Item: {item.get('name')}, Price: {item_price} cents, Quantity: {qty}")
            
            if item.get('modifiers'):
                for mod in item['modifiers']:
                    mod_price = mod.get('price', 0)
                    mod_qty = mod.get('quantity', 1)
                    modifier_cost += mod_price * mod_qty
                    logger.debug(f"  Modifier: {mod.get('name')}, Price: {mod_price} cents, Quantity: {mod_qty}")
            
            item_total = (item_price + modifier_cost) * qty
            subtotal += item_total
            
            # Build item summary with modifiers
            item_summary = item.get('name', 'Item')
            if item.get('modifiers'):
                mod_names = [mod.get('name') for mod in item['modifiers'] if mod.get('name')]
                if mod_names:
                    item_summary += f" with {', '.join(mod_names)}"
            items_summary.append(f"{item_summary} is ${item_total / 100:.2f}")
            logger.debug(f"  Item total: {item_total} cents (${item_total / 100:.2f})")
        
        logger.info(f"Subtotal: {subtotal} cents (${subtotal / 100:.2f})")
        
        # Fetch actual tax rate from Clover
        tax_rate_percent = 8.0  # Default fallback
        tax_name = "tax"
        
        try:
            tax_response = clover_client.get_tax_rates()
            if tax_response.get('success'):
                # Use the COMBINED rate (e.g. GST + HST) so the quoted total
                # matches the order created in Clover, which applies every rate.
                tax_rate_percent = tax_response.get('combined_rate', tax_response.get('default_rate', 8.0))
                applied_tax_names = tax_response.get('applied_tax_names')
                if applied_tax_names:
                    tax_name = " and ".join(applied_tax_names)
                else:
                    tax_name = tax_response.get('default_tax_name', 'tax')
                logger.info(f"Using merchant tax rate: {tax_rate_percent}% ({tax_name})")
            else:
                logger.warning(f"Could not fetch tax rate, using default: {tax_rate_percent}%")
        except Exception as e:
            logger.error(f"Error fetching tax rate: {e}, using default: {tax_rate_percent}%")
        
        # Calculate tax using merchant's rate (keep as integer cents, round properly)
        tax = round(subtotal * (tax_rate_percent / 100))
        total = subtotal + tax
        
        logger.info(f"Tax: {tax} cents (${tax / 100:.2f}), Total: {total} cents (${total / 100:.2f})")
        
        # Build confirmation message
        confirmation = f"Your order is {', '.join(items_summary)}. "
        confirmation += f"With {tax_name}, your total comes to ${total / 100:.2f}. "
        confirmation += "Is that okay?"
        
        logger.info(f"Sending price confirmation to customer: {confirmation}")
        
        context.userdata.price_confirmed = True
        
        # Use session.say() to pipe text DIRECTLY to TTS, bypassing the LLM entirely.
        # generate_reply(instructions=...) routes through the LLM which paraphrases/shortens the message.
        # session.say() guarantees verbatim output.
        await context.session.say(confirmation)
        logger.info("Price confirmation announced via session.say()")
        
        # Set state flags to prevent duplicate confirmations
        context.userdata.awaiting_price_confirmation_response = True
        context.userdata.last_confirmed_item_count = len(validated_items)
        context.userdata.last_price_confirmation_time = time.time()

        # Store sorted-list signature for exact duplicate detection
        # Includes modifier IDs so plain vs modifier variants are treated as different
        confirmed_item_signature = tuple(sorted(_make_item_sig(item) for item in validated_items))
        context.userdata.last_confirmed_item_signature = confirmed_item_signature

        logger.info(f"✅ Set awaiting_price_confirmation_response=True, last_confirmed_item_count={len(validated_items)}")
        logger.info(f"✅ Stored confirmed item signature: {confirmed_item_signature}")
        
        # IMPORTANT: Cancel any running inactivity timer during price confirmation
        # Customer needs time to respond to confirmation question
        if hasattr(context.userdata, 'agent_instance') and context.userdata.agent_instance:
            if context.userdata.agent_instance.inactivity_timer:
                context.userdata.agent_instance.inactivity_timer.cancel()
                logger.info("Inactivity timer cancelled - waiting for customer to confirm price")
        
        logger.info(f"Price confirmation sent successfully: ${total / 100:.2f}")
        logger.info("=" * 60)
        logger.info("CONFIRM_ORDER_WITH_PRICE COMPLETED SUCCESSFULLY")
        logger.info("=" * 60)
        
        # Price announced via session.say() — no LLM instructions needed.
        # Just signal next step: wait for customer yes/okay, then ask for name.
        stored_name = getattr(context.userdata, 'stored_customer_name', None)
        
        if stored_name:
            logger.info(f"Stored customer name found: '{stored_name}' - telling LLM to wait for customer yes")
            return f"[Price announced to customer via TTS. Stay silent and wait for customer to say yes or okay. When they confirm, call create_order with name='{stored_name}' — do NOT ask for the name again and do NOT say anything until customer responds.]"
        
        return "[Price announced to customer via TTS. Stay silent and wait for customer to respond. If customer says yes or okay, ask for their name then call create_order. If customer wants changes, handle modifications. Do NOT say anything or proceed until customer responds.]"
        
    except Exception as e:
        logger.error("=" * 60)
        logger.error(f"ERROR IN CONFIRM_ORDER_WITH_PRICE: {str(e)}")
        logger.error(f"Error type: {type(e).__name__}")
        logger.error("=" * 60)
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        return f"I encountered an error calculating the total. Please try again."

@function_tool(
    name="create_order",
    description="Execute order after customer confirms price AND provides their name. Flow: confirm_order_with_price → customer says 'yes' → you ask for name → customer gives name → call this function. No need to pass items - the server already has them tracked from add_item_to_order and confirm_order_with_price."
)
async def create_order(
    context: RunContext,
    customer_name: Annotated[str, Field(description="Customer's name")],
    order_note: Annotated[Optional[str], Field(description="Any dietary restrictions or allergies the customer mentioned during the call, e.g. 'Allergic to peanuts' or 'No dairy'. Leave empty if customer mentioned none.")] = None
) -> None:
    # Extract customer phone number from SIP participant attributes
    customer_phone = extract_livekit_call_info(context.userdata.ctx, 'caller')
    
    if not customer_phone:
        logger.error("Could not extract customer phone number from SIP attributes")
        await context.session.generate_reply(instructions="I'm sorry, I'm having trouble processing your order right now. Please try calling again.")
        return "Could not extract customer phone number from call information"
    
    logger.info(f"Extracted customer phone number: {customer_phone}")
    
    # GUARD: Prevent multiple order creations in the same session
    if hasattr(context.userdata, 'order_already_created') and context.userdata.order_already_created:
        logger.warning("Order already created in this session - blocking duplicate order creation")
        return "Order has already been placed. Your order is being prepared."
    
    if not hasattr(context.userdata, 'price_confirmed') or not context.userdata.price_confirmed:
        error_message = "I need to confirm the total price first. Let me calculate that for you."
        await context.session.generate_reply(instructions=f"Use Exactly: {error_message}")
        return "Price not confirmed - cannot create order yet"
    
    logger.info("Price confirmation verified, proceeding with order creation...")

    # SERVER-SIDE ITEM TRACKING: Always use validated_order_items set by confirm_order_with_price
    if not hasattr(context.userdata, 'validated_order_items') or not context.userdata.validated_order_items:
        logger.error("❌ No validated_order_items found. confirm_order_with_price must be called first.")
        return (
            "ERROR: No validated order items found. "
            "Please call confirm_order_with_price() first to validate and confirm the items with the customer."
        )

    order_items = context.userdata.validated_order_items
    logger.info(f"✅ Using {len(order_items)} server-side validated items: {[item.get('name') for item in order_items]}")
    logger.info(f"Processing order with {len(order_items)} items: {[item.get('name') for item in order_items]}")
    
    # VALIDATE ORDER ITEMS BEFORE PROCESSING
    logger.info("Validating order items before creating order...")
    
    # Get menu items and structured menu from the assistant instance
    menu_items = []
    menu_structured = {}
    try:
        # Access the agent instance from userdata to get cached menu
        if hasattr(context.userdata, 'agent_instance') and context.userdata.agent_instance:
            menu_items = getattr(context.userdata.agent_instance, 'menu_items', [])
            menu_structured = getattr(context.userdata.agent_instance, 'menu_items_structured', {})
            logger.info(f"Retrieved {len(menu_items)} menu items and {len(menu_structured)} structured items from assistant instance")
        else:
            logger.warning("Could not access assistant instance for menu validation")
    except Exception as e:
        logger.warning(f"Error accessing menu from assistant instance: {e}")
    
    # Fallback: If no cached menu available, fetch directly from API
    if (not menu_items or menu_items == ["Menu temporarily unavailable"]) and not menu_structured:
        logger.info("Cached menu not available, fetching fresh menu from API...")
        
        # Retry logic for menu fetching
        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                if attempt > 0:
                    logger.info(f"Retrying menu fetch (attempt {attempt + 1}/{max_retries + 1})...")
                
                menu_response = clover_client.get_menu(structured=True)
                if menu_response.get('success'):
                    menu_items = menu_response.get('menu_items', [])
                    menu_structured = menu_response.get('menu_items_structured', {})
                    logger.info(f"Successfully fetched {len(menu_items)} menu items from API for validation")
                    break  # Success, exit retry loop
                else:
                    logger.error(f"Failed to fetch menu from API: {menu_response.get('error')}")
                    if attempt == max_retries:
                        logger.error("Max retries reached for menu fetching")
            except Exception as e:
                logger.error(f"Error fetching menu from API for validation (attempt {attempt + 1}): {e}")
                if attempt == max_retries:
                    logger.error("Max retries reached for menu fetching due to exceptions")
    
    # Validate using the cached menu (prefer structured menu for ID validation)
    validation_result = validate_order_items_with_menu(order_items, menu_items, menu_structured)
    
    # Handle invalid items gracefully
    if not validation_result['valid'] and validation_result['invalid_items']:
        invalid_item_names = [item['name'] for item in validation_result['invalid_items']]
        valid_items = validation_result.get('valid_items', [])
        
        logger.warning(f"Found {len(validation_result['invalid_items'])} invalid items, keeping {len(valid_items)} valid items")
        
        # If we have some valid items, continue with those
        if valid_items:
            # Update order_items to only include valid ones
            order_items = valid_items
            
            # Inform customer about invalid items and ask if they want to add something else
            if len(invalid_item_names) == 1:
                error_message = f"I apologize, but {invalid_item_names[0]} is not available on our menu right now. I'll continue with your other items. Would you like to add anything else, or should I confirm your order?"
            else:
                error_message = f"I apologize, but these items are not available: {', '.join(invalid_item_names)}. I'll continue with your other items. Would you like to add anything else, or should I confirm your order?"
            
            await context.session.generate_reply(instructions=f"Say this naturally: {error_message}")
            logger.info(f"Continuing order with {len(valid_items)} valid items after removing invalid items")
            # Don't return - continue processing with valid items
        else:
            # All items are invalid
            error_message = f"I'm sorry, but I couldn't find these items in our current menu: {', '.join(invalid_item_names)}. Could you please choose from our available menu items? Would you like me to tell you what we have?"
            await context.session.generate_reply(instructions=f"Use Exactly: {error_message}")
            return f"All items invalid: {', '.join(invalid_item_names)}"
    elif not validation_result['valid']:
        # Generic validation error (shouldn't happen, but keep as fallback)
        logger.error(f"Order validation failed: {validation_result['error']}")
        error_message = "I'm sorry, but there seems to be an issue with the items you've selected. Could you please tell me what you'd like to order from our menu?"
        await context.session.generate_reply(instructions=f"Use Exactly: {error_message}")
        return f"Order validation failed: {validation_result['error']}"
    
    logger.info("Order items validated successfully, proceeding with order creation...")
    
    # Mark order as confirmed
    context.userdata.order_confirmed = True

    # Build line items first
    line_items = []
    total_amount = 0
    
    for item in order_items:
        quantity = item.get('quantity', 1)
        for i in range(quantity):
            line_item = {
                'item': {
                    'id': item['id']
                },
                'price': item['price'],
                'note': item.get('note'),
                # Don't set unitQty - let it default to 1 for each line item
            }
            
            # Add modifications (modifiers) if present
            if item.get('modifiers'):
                modifications = []
                for modifier in item['modifiers']:
                    modifier_quantity = modifier.get('quantity', 1)
                    for j in range(modifier_quantity):
                        modifier_obj = {
                            'available': 'true',
                            'price': str(modifier.get('price', 0)),
                            'name': modifier['name']
                        }
                        
                        # Get modifier group ID if not provided
                        modifier_group_id = modifier.get('modifier_group_id')
                        if not modifier_group_id and modifier.get('id'):
                            modifier_group_id = clover_client.get_modifier_group_for_modifier(modifier['id'])
                        
                        # Add modifier group information if available
                        if modifier_group_id:
                            modifier_obj['modifierGroup'] = {
                                'id': modifier_group_id
                            }
                        
                        modifications.append({
                            'modifier': modifier_obj
                        })
                
                if modifications:
                    line_item['modifications'] = modifications
            
            line_items.append(line_item)
            total_amount += item['price']

    # Use the API client to create the order BEFORE hanging up
    try:
        # Filler to cover order-creation API latency.
        # allow_interruptions=False prevents the agent entering listening mode mid-phrase.
        _filler = random.choice([
            "Perfect! Placing your order now.",
            "Great! Sending that to the kitchen.",
            "Wonderful! Processing your order.",
        ])
        await context.session.say(_filler, allow_interruptions=False)

        logger.info(f"Creating order in Clover API with {len(order_items)} items...")
        logger.info(f"Order items being sent to API: {[{'id': item.get('id'), 'name': item.get('name'), 'price': item.get('price'), 'modifiers': [m.get('name') for m in item.get('modifiers', [])]} for item in order_items]}")
        if order_note:
            logger.info(f"Order note (dietary/allergy): {order_note}")
        order_result = clover_client.create_order(customer_name, customer_phone, order_items, order_note=order_note)
        
        if order_result.get('success'):
            context.userdata.price_confirmed = False  # Reset for future orders
            context.userdata.order_already_created = True  # Prevent duplicate orders in this session
            context.userdata.awaiting_price_confirmation_response = False  # Reset confirmation state
            context.userdata.last_confirmed_item_count = 0  # Reset item count
            context.userdata.last_price_confirmation_time = 0  # Reset timestamp
            context.userdata.last_confirmed_item_signature = None  # Reset item signature
            context.userdata.stored_customer_name = None  # Clear stored name after successful order
            logger.info(f"Order created successfully: {order_result.get('order')}")
            
            # Send SMS confirmation (fire-and-forget)
            try:
                order_data = order_result.get('order', {})
                order_id = order_data.get('id', 'N/A')
                
                # Get callee phone (Twilio number) for SMS 'from' field
                callee_phone = extract_livekit_call_info(context.userdata.ctx, 'callee')
                
                # Get restaurant name from agent instance
                rest_name = "the restaurant"
                if hasattr(context.userdata, 'agent_instance') and context.userdata.agent_instance:
                    rest_name = getattr(context.userdata.agent_instance, 'restaurant_name', None) or "the restaurant"
                
                if callee_phone and customer_phone:
                    send_order_confirmation_sms_async(
                        to_phone=customer_phone,
                        from_phone=callee_phone,
                        customer_name=customer_name,
                        order_id=order_id,
                        order_items=order_items,
                        restaurant_name=rest_name
                    )
                else:
                    logger.warning(f"Could not send SMS - missing phone numbers. Callee: {callee_phone}, Customer: {customer_phone}")
            except Exception as sms_error:
                logger.error(f"Error queuing SMS confirmation (non-blocking): {sms_error}")
            
            # Deliver verbatim goodbye directly via TTS — bypasses LLM to prevent paraphrasing.
            # allow_interruptions=False ensures the farewell plays fully before the line drops.
            logger.info("Speaking order confirmation and goodbye to customer...")
            try:
                await context.session.say(
                    "Perfect! Your order has been sent to the kitchen. Have a great day, goodbye!",
                    allow_interruptions=False
                )
                logger.info("Order confirmation spoken successfully")
            except Exception as say_error:
                logger.error(f"Error speaking order confirmation: {say_error}")

            # Buffer to allow TTS audio to finish playing before the line is dropped.
            # ~12 words at normal pace takes ~4 seconds.
            await asyncio.sleep(4)

            # Hang up immediately — the order is done, no reason to keep the call open.
            if hasattr(context.userdata, 'agent_instance') and context.userdata.agent_instance:
                logger.info("Hanging up call after successful order creation")
                await context.userdata.agent_instance.hangup_call()
            else:
                logger.warning("Could not access agent instance for hangup — call will close on its own")

            return "Order placed successfully."
        else:
            error_msg = order_result.get('error', 'Unknown error')
            logger.error(f"Error creating order: {error_msg}")
            return f"I encountered an error while confirming your order: {error_msg}. Please try again."

    except Exception as e:
        logger.error(f"Error in create_order: {e}")
        return f"I encountered an error while confirming your order: {str(e)}. Please try again."


class OptimizedAssistant(Agent):
    def __init__(self, job_context=None, role_part: str = None, restaurant_info_part: str = None, fallback_number: str = None, merchant_id: str = None, restaurant_name: str = None) -> None:
        self.job_context = job_context
        # Store fallback_number for transfer calls
        self.fallback_number = fallback_number
        # Store merchant_id for this voice agent's restaurant
        self.merchant_id = merchant_id
        # Store restaurant name for SMS confirmations
        self.restaurant_name = restaurant_name
        # Store room reference for disconnection
        self.room = None
        # Initialize parent Agent class first with instructions
        
        print("=== OptimizedAssistant Initialization Started ===")
        print("Fetching menu and categories from Clover...")
        
        # Set merchant_id on the global clover_client so all API calls use the correct merchant
        if merchant_id:
            logger.info(f"Setting clover_client merchant_id to: {merchant_id}")
            clover_client.merchant_id = merchant_id
        else:
            logger.warning("No merchant_id provided to OptimizedAssistant - will use default merchant lookup")
        
        # Use default fallbacks if not provided
        if not role_part:
            logger.warning("No role_part provided, using default")
            role_part = DEFAULT_ROLE_PART
        
        if not restaurant_info_part:
            logger.warning("No restaurant_info_part provided, using default")
            restaurant_info_part = DEFAULT_RESTAURANT_INFO_PART
        
        # Retry logic for initial menu loading
        menu_items = ["Menu temporarily unavailable"]
        menu_items_structured = {}  # Structured menu for modifier validation
        max_retries = 2
        menu_fetch_failed = False
        
        for attempt in range(max_retries + 1):
            try:
                if attempt > 0:
                    print(f"Retrying menu fetch during initialization (attempt {attempt + 1}/{max_retries + 1})...")
                else:
                    print("Making request to Flask app API endpoint for menu...")
                
                # Use the API client to fetch menu (includes structured data)
                menu_response = clover_client.get_menu(structured=True)
                
                if menu_response.get('success'):
                    menu_items = menu_response.get('menu_items', [])
                    menu_items_structured = menu_response.get('menu_items_structured', {})
                    print(f"Successfully fetched {len(menu_items)} menu items from API")
                    print(f"Structured menu data available for {len(menu_items_structured)} items")
                    break  # Success, exit retry loop
                else:
                    print(f"Error fetching menu from API: {menu_response.get('error')}")
                    if attempt == max_retries:
                        menu_fetch_failed = True
                        print("Max retries reached during initialization - using fallback menu")
               
            except Exception as e:
                print(f"Error fetching menu from API (attempt {attempt + 1}): {e}")
                if attempt == max_retries:
                    menu_fetch_failed = True
                    print("Max retries reached during initialization due to exceptions - using fallback menu")
        
        # If menu fetch failed, log token expiration details to help diagnose the issue
        if menu_fetch_failed:
            try:
                logger.warning("=" * 60)
                logger.warning("⚠️  MENU FETCH FAILED - CHECKING CLOVER AUTH STATUS")
                logger.warning("=" * 60)
                
                auth_status = clover_client.get_auth_status()
                
                if auth_status.get('status') == 'expired':
                    logger.error("🔴 CLOVER TOKENS EXPIRED - RE-AUTHENTICATION REQUIRED")
                    logger.error(f"   Status: {auth_status.get('status')}")
                    logger.error(f"   Message: {auth_status.get('message')}")
                    logger.error(f"   Merchant ID: {auth_status.get('merchant_id')}")
                    logger.error(f"   Access Token Expired: {auth_status.get('access_token_expired')}")
                    logger.error(f"   Refresh Token Expired: {auth_status.get('refresh_token_expired')}")
                    if auth_status.get('access_token_expires_in_seconds'):
                        days_ago = abs(auth_status.get('access_token_expires_in_seconds', 0)) // 86400
                        logger.error(f"   Access Token Expired: {days_ago} days ago")
                    if auth_status.get('refresh_token_expires_in_seconds'):
                        days_ago = abs(auth_status.get('refresh_token_expires_in_seconds', 0)) // 86400
                        logger.error(f"   Refresh Token Expired: {days_ago} days ago")
                    logger.error(f"   Action Required: {auth_status.get('action_required')}")
                    logger.error("   To fix: Go to Clover Merchant Dashboard > Apps > Reinstall the app")
                elif auth_status.get('status') == 'access_token_expired':
                    logger.warning("🟡 Access token expired but refresh token is valid")
                    logger.warning(f"   Token should auto-refresh on next API call")
                elif auth_status.get('status') == 'unauthenticated':
                    logger.error("🔴 NO CLOVER TOKENS FOUND - AUTHENTICATION REQUIRED")
                    logger.error(f"   Action Required: {auth_status.get('action_required')}")
                else:
                    logger.warning(f"🟡 Auth status: {auth_status.get('status')}")
                    logger.warning(f"   Message: {auth_status.get('message')}")
                
                logger.warning("=" * 60)
                logger.warning("⚠️  USING FALLBACK MENU - ORDER VALIDATION MAY NOT WORK")
                logger.warning("=" * 60)
                
            except Exception as auth_error:
                logger.error(f"Could not fetch auth status: {auth_error}")

        # Replace all placeholders: ROLE_PART, RESTAURANT_INFO_PART, and AUGMENTED_PART
        instructions = PROMPT.replace("[ROLE_PART]", role_part) \
                             .replace("[RESTAURANT_INFO_PART]", restaurant_info_part) \
                             .replace("[AUGMENTED_PART]", "\n".join(menu_items))
        
        logger.info("Prompt placeholders replaced with dynamic content")
        super().__init__(instructions=instructions, tools=[add_item_to_order, confirm_order_with_price, create_order])

        # Store menu items for validation purposes
        self.menu_items = menu_items
        # Store structured menu for modifier validation
        self.menu_items_structured = menu_items_structured
        
        self.cached_responses = {
            "Order_Completed": "Your order will be ready in approximately 20 minutes. Thank you for choosing our restaurant! Have a wonderful day!"
        }

        # Add fallback responses for when API calls fail
        self.fallback_responses = {
            "api_error": "I'm experiencing some technical difficulties. Please try again in a moment.",
            "timeout_error": "The connection is a bit slow right now. Let me try that again.",
        }
        self.last_utterance_end = 0
        self.processing_start = 0
        self.silence_timer = None
        self.min_silence_duration = 0.3  # 1 second silence threshold
        
        # Inactivity timer - safety fallback only; direct hangup in create_order handles the normal case
        self.inactivity_timer = None
        self.inactivity_timeout = 15.0  # 15 seconds — only fires if direct hangup fails


    @function_tool(
        name="transfer_call",
        description="Transfer the call to the human agent in case user ask to speak to a human agent."
    )
    async def transfer_call(self, context: RunContext_T) -> str:
        """
        Transfer the SIP call to a human agent.
        
        This function handles the complete transfer process including:
        - Finding SIP participants in the room
        - Validating transfer configuration
        - Executing the transfer via LiveKit API
        - Providing fallback options if transfer fails
        
        Returns:
            str: Status message indicating transfer result
        """
        try:
            room = context.userdata.ctx.room
            
            # Get the transfer number - first try from instance, then from database
            transfer_number = self.fallback_number
            
            if not transfer_number:
                # Fallback: fetch from database using context
                logger.info("Fallback number not in instance, fetching from database...")
                voice_agent_data = await get_voice_agent_data(context.userdata.ctx)
                if voice_agent_data:
                    transfer_number = voice_agent_data.get('fallback_number')
            
            if not transfer_number:
                logger.error("Fallback number not configured in voice agent data")
                await self.session.generate_reply(user_input="I'm sorry, the transfer number is not configured. Is there something else I can help with?")
                return "Transfer failed - no fallback number configured"
            
            # Format phone number if needed (ensure it has tel: prefix for SIP)
            if transfer_number and not transfer_number.startswith('tel:'):
                # Remove any existing formatting (keep + for country code detection)
                # First check if it already has + prefix
                has_plus = transfer_number.startswith('+')
                cleaned_number = transfer_number.replace('-', '').replace(' ', '').replace('(', '').replace(')', '')
                if has_plus:
                    # Number already has +, just add tel: prefix
                    transfer_number = f"tel:{cleaned_number}"
                elif cleaned_number.startswith('1') and len(cleaned_number) == 11:
                    # US number with country code (no +)
                    transfer_number = f"tel:+{cleaned_number}"
                elif len(cleaned_number) == 10:
                    # US number without country code, add +1
                    transfer_number = f"tel:+1{cleaned_number}"
                else:
                    # International number without +, add it
                    transfer_number = f"tel:+{cleaned_number}"
            
            logger.info(f"Attempting to transfer call to: {transfer_number}")
            
            # Find SIP participants in the room
            sip_participants = []
            for participant in room.remote_participants.values():
                # Check if participant has SIP-related metadata or identity
                if (participant.metadata and 'sip' in participant.metadata.lower()) or \
                   (participant.identity and any(char.isdigit() for char in participant.identity)):
                    sip_participants.append(participant.identity)
                    logger.info(f"Found SIP participant: {participant.identity}")

            if not sip_participants:
                logger.warning("No SIP participants found in the room")
                await self.session.generate_reply(user_input="I'm sorry, I cannot transfer this call as it's not a phone call. Is there something else I can help with?")
                return "Transfer failed - no SIP participants found"

            # Use the first SIP participant found
            target_participant = sip_participants[0]
            logger.info(f"Transferring SIP participant: {target_participant}")

            # Notify user about transfer
            await self.session.generate_reply(user_input=f"Transferring you to our Human Agent in a moment. Please hold.")
            await asyncio.sleep(6)

            # Initialize LiveKit API if needed
            userdata = context.userdata
            if not userdata.livekit_api:
                livekit_url = os.getenv('LIVEKIT_URL')
                api_key = os.getenv('LIVEKIT_API_KEY')
                api_secret = os.getenv('LIVEKIT_API_SECRET')
                logger.debug(f"Initializing LiveKit API client with URL: {livekit_url}")
                userdata.livekit_api = api.LiveKitAPI(
                    url=livekit_url,
                    api_key=api_key,
                    api_secret=api_secret
                )

            # Create and execute transfer request
            transfer_request = proto_sip.TransferSIPParticipantRequest(
                participant_identity=target_participant,
                room_name=room.name,
                transfer_to=transfer_number,
                play_dialtone=True
            )
            logger.debug(f"Transfer request: {transfer_request}")

            try:
                await userdata.livekit_api.sip.transfer_sip_participant(transfer_request)
                logger.info(f"Successfully transferred participant {target_participant} to {transfer_number}")
                return f"Transfer successful for participant {target_participant}"
                
            except Exception as transfer_error:
                logger.error(f"SIP transfer failed with error: {transfer_error}")
                
                # Check if it's a 403 FORBIDDEN error
                if "403" in str(transfer_error) or "FORBIDDEN" in str(transfer_error):
                    logger.warning("SIP transfer failed due to 403 FORBIDDEN - this is likely a Twilio configuration issue")
                    
                    # Provide alternative transfer method
                    await self._handle_transfer_fallback(transfer_number)
                    return f"Transfer failed due to configuration issue, provided alternative contact information"
                else:
                    # Re-raise other errors
                    raise transfer_error

        except Exception as e:
            logger.error(f"Failed to transfer call: {e}", exc_info=True)
            await self.session.generate_reply(user_input="I'm sorry, I couldn't transfer your call. Is there something else I can help with?")
            return f"Transfer failed: {str(e)}"

    async def _handle_transfer_fallback(self, transfer_number: str) -> None:
        """
        Handle transfer fallback when SIP transfer fails due to configuration issues.
        
        Args:
            transfer_number (str): The phone number to provide to the user
        """
        try:
            # Provide user with alternative contact method
            fallback_message = (
                f"I apologize, but I'm unable to transfer your call automatically due to a technical configuration. "
                f"Please call our human agent directly at {transfer_number}. "
                f"They will be happy to assist you with your order or any questions you may have. "
                f"Is there anything else I can help you with while you're on the line?"
            )
            
            await self.session.generate_reply(user_input=fallback_message)
            
        except Exception as e:
            logger.error(f"Error in transfer fallback: {e}")
            await self.session.generate_reply(user_input="I'm sorry, I couldn't complete the transfer. Please call our main number for assistance.")


    async def on_user_transcript(self, transcript: str, language: str) -> None:
        """Handle user transcripts and implement custom turn detection logic."""
        logger.debug(f"Received transcript: '{transcript}'")
        
        # Reset silence timer when we get any transcript
        if self.silence_timer:
            self.silence_timer.cancel()
        
        # CRITICAL: Reset inactivity timer when user responds (even fillers)
        # This ensures timer only triggers on prolonged silence, not during active conversation
        if self.inactivity_timer:
            self.inactivity_timer.cancel()
            logger.debug("Inactivity timer cancelled - user is speaking")
        
        # Check if transcript contains filler words or is very short
        filler_words = ['um', 'uh', 'ah', 'er', 'hmm', 'umm', 'aahh']
        transcript_lower = transcript.lower().strip()
        
        # CRITICAL: Do NOT treat order completion phrases as fillers!
        # These phrases should trigger confirm_order_with_price, not filler handling
        order_done_phrases = ["that's it", "thats it", "that's all", "thats all", "no", "no thanks", "nothing else", "i'm done", "im done", "nope", "that's everything", "thats everything"]
        
        # Check if this is an order completion phrase - if so, let LLM handle it normally
        is_order_done = any(phrase in transcript_lower for phrase in order_done_phrases)
        
        # If it's a filler word or very short (but NOT an order completion phrase), set up a timer to respond
        if not is_order_done and (transcript_lower in filler_words or len(transcript_lower) <= 3):
            # Set up a timer to respond after 1 second if no further input
            self.silence_timer = asyncio.create_task(self._handle_silence_after_filler())
        
        # Continue with normal processing
        await super().on_user_transcript(transcript, language)

    async def _handle_silence_after_filler(self) -> None:
        """Handle silence after filler words by prompting the user."""
        try:
            await asyncio.sleep(self.min_silence_duration)
            
            # If we reach here, it means silence after filler word
            await self.session.generate_reply(
                instructions="Use Exactly: I'm here to help! Could you please let me know what you'd like to order or if you have any questions about our menu?"
            )
        except asyncio.CancelledError:
            # Timer was cancelled, meaning user continued speaking
            pass

    async def on_user_speech_start(self) -> None:
        """Handle when user starts speaking."""
        # Cancel any pending silence timer
        if self.silence_timer:
            self.silence_timer.cancel()
        
        # Cancel inactivity timer when user starts speaking
        if self.inactivity_timer:
            self.inactivity_timer.cancel()
            logger.debug("Inactivity timer cancelled - user is speaking")
        
        await super().on_user_speech_start()

    async def on_user_speech_end(self) -> None:
        """Handle when user stops speaking."""
        self.last_utterance_end = time.time()
        
        # Set up a timer to check for short silence (1 second)
        self.silence_timer = asyncio.create_task(self._handle_silence_after_speech())
        
        await super().on_user_speech_end()
    
    def start_inactivity_timer(self):
        """
        Public method to start the inactivity timer.
        Only called AFTER order is confirmed and sent to kitchen.
        Timer will disconnect call if user is inactive for 60 seconds.
        """
        logger.info(f"Starting inactivity timer (60s timeout) - order sent to kitchen")
        if self.inactivity_timer:
            self.inactivity_timer.cancel()
            logger.debug("Cancelled previous inactivity timer")
        self.inactivity_timer = asyncio.create_task(self._handle_user_inactivity())

    async def _handle_silence_after_speech(self) -> None:
        """Handle silence after speech by prompting the user."""
        try:
            await asyncio.sleep(self.min_silence_duration)
            
            # If we reach here, it means silence after speech
            await self.session.generate_reply(
                instructions="Use Exactly: I'm listening! Please go ahead with your order or let me know if you need any assistance."
            )
        except asyncio.CancelledError:
            # Timer was cancelled, meaning user continued speaking
            pass
    
    async def _handle_user_inactivity(self) -> None:
        """Handle longer periods of inactivity by disconnecting after 1 minute."""
        try:
            await asyncio.sleep(self.inactivity_timeout)
            
            # If we reach here, user has been inactive for 60 seconds - disconnect immediately
            logger.warning(f"User inactive for {self.inactivity_timeout} seconds, ending conversation gracefully")
            await self.session.generate_reply(
                instructions="Use Exactly: I haven't heard from you. If you need assistance later, feel free to call us back. Have a great day!"
            )
            await asyncio.sleep(3)
            logger.info("Disconnecting call due to user inactivity")
            await self.hangup_call()
                
        except asyncio.CancelledError:
            # Timer was cancelled, meaning user became active
            logger.debug("Inactivity timer cancelled - user is active")
            pass

    async def hangup_call(self) -> None:
        try:
            identity = extract_livekit_call_info(self.job_context, 'identity')
            if not identity:
                logger.warning("No SIP participant found for hangup")
                return

            livekit_url = os.getenv('LIVEKIT_URL')
            api_key = os.getenv('LIVEKIT_API_KEY')
            api_secret = os.getenv('LIVEKIT_API_SECRET')
            
            if not all([livekit_url, api_key, api_secret]):
                logger.error("Missing LiveKit API credentials for hangup")
                return

            livekit_api = api.LiveKitAPI(
                url=livekit_url,
                api_key=api_key,
                api_secret=api_secret
            )

            # Create RoomParticipantIdentity request as per LiveKit docs
            remove_request = RoomParticipantIdentity(
                room=self.room.name,
                identity=identity
            )

            await livekit_api.room.remove_participant(remove_request)

            logger.info("SIP call hung up successfully")
            
            # Clean up
            await livekit_api.aclose()

        except Exception as e:
            logger.error(f"Error hanging up call: {e}")


async def entrypoint(ctx: agents.JobContext):
    # Remove LiveKit's JSON handlers to prevent duplicate log output
    # This must be done here because cli.run_app() adds handlers after module load
    _root_logger = logging.getLogger()
    # Keep only the first handler (our basicConfig handler), remove LiveKit's JSON handler
    if len(_root_logger.handlers) > 1:
        _root_logger.handlers = _root_logger.handlers[:1]
    # Also clear any handlers on livekit loggers
    for _logger_name in ['livekit', 'livekit.agents', 'livekit.rtc', 'livekit.plugins']:
        _lk_log = logging.getLogger(_logger_name)
        _lk_log.handlers.clear()
        _lk_log.propagate = True
   
    usage_collector = metrics.UsageCollector()
    await ctx.connect(auto_subscribe=AutoSubscribe.AUDIO_ONLY)

    voice_agent_data = await get_voice_agent_data(ctx)
    
    voice_id = voice_agent_data.get('voice_id')
    role_part = voice_agent_data.get('role_part', DEFAULT_ROLE_PART)
    restaurant_info_part = voice_agent_data.get('restaurant_info_part', DEFAULT_RESTAURANT_INFO_PART)
    greeting_message = voice_agent_data.get('greeting_message', "Hello, how can I help you today?")
    fallback_number = voice_agent_data.get('fallback_number')
    merchant_id = voice_agent_data.get('merchant_id')
    restaurant_name = voice_agent_data.get('restaurant_name')
    
    logger.info(f"Voice ID: {voice_id}")
    logger.info(f"Merchant ID: {merchant_id}")
    logger.info(f"Restaurant Name: {restaurant_name}")
    logger.debug(f"Role part loaded: {role_part[:50]}...")  # Log first 50 chars
    logger.debug(f"Restaurant info loaded: {restaurant_info_part[:50]}...")  # Log first 50 chars
    logger.debug(f"Greeting message: {greeting_message}")
    logger.debug(f"Fallback number: {fallback_number}")

    # Optimize audio processing settings for lower latency and better noise handling
    apm = AudioProcessingModule(
        echo_cancellation=True,
        noise_suppression=True,   # <-- enable WebRTC noise suppression (fallback)
        high_pass_filter=True,
        auto_gain_control=True
    )

    print("Preloading models...")
    # Use lighter models for faster processing
    vad = silero.VAD.load()  # Use smaller VAD model
    
    # Configure turn detector with fallback handling for production
    # Note: Turn detector can cause runtime assertion errors when prediction fails
    # Using None (basic VAD-based turn detection) is more reliable for production
    # EnglishModel() has IPC timeout issues on Windows - using VAD-based turn detection
    turn_detector = None
    logger.info("Using VAD-based turn detection for better reliability (Windows compatible)")
    
    # Alternative: If you want to use EnglishModel on Linux/Mac, uncomment below:
    # try:
    #     turn_detector = EnglishModel()
    #     print("English turn detector model loaded successfully")
    # except Exception as e:
    #     print(f"Warning: Could not load English turn detector model: {e}")
    #     print("Falling back to basic turn detection...")
    #     turn_detector = None
    
    print("Models loaded successfully")

    userdata = UserData()
    userdata.ctx = ctx
    
    assistant = AgentSession(
        userdata=userdata,  
        stt=deepgram.STT(
            model="nova-2",
            language="en",
            interim_results=True,
            smart_format=True,
            punctuate=True,
            #profanity_filter=False,
        ),
        llm=openai.LLM(
            model="gpt-4o-mini",
            temperature=0.3,
        ),
        tts=cartesia.TTS(
            model="sonic-3",
            voice=voice_id,
            language="en",
        ),
        vad=vad,
        turn_detection=turn_detector,
        min_endpointing_delay=0.5,
        max_endpointing_delay=1.0,
        min_interruption_duration=0.2,
        allow_interruptions=True,
        # Add audio processing module for noise cancellation
        #audio_processing_module=apm,
    )

    @assistant.on("metrics_collected")
    def _on_metrics_collected(ev: MetricsCollectedEvent):
        usage_collector.collect(ev.metrics)
    
    async def log_final_usage():
        try:
            summary = usage_collector.get_summary()
            print(f"Session Usage Summary: {summary}")
        except Exception as e:
            print(f"Error getting usage summary: {e}")


    # Start the assistant
    #agent_instance = OptimizedAssistant()
    #print(f"Starting assistant with agent: {agent_instance}")
    
    # Create agent instance with dynamic role, restaurant info, fallback number, merchant_id, and restaurant_name
    agent_instance = OptimizedAssistant(
        job_context=ctx,
        role_part=role_part,
        restaurant_info_part=restaurant_info_part,
        fallback_number=fallback_number,
        merchant_id=merchant_id,
        restaurant_name=restaurant_name
    )
    
    # Set the room reference for call disconnection
    agent_instance.room = ctx.room
    
    # Set the agent instance in userdata BEFORE starting for access to methods
    userdata.agent_instance = agent_instance
    
    # STT Transcript Logging - Log user speech transcripts
    @assistant.on("user_input_transcribed")
    def _on_user_input_transcribed(ev):
        # Log in same format as LiveKit's internal transcript logging for consistency
        transcript = ev.transcript if hasattr(ev, 'transcript') else str(ev)
        logger.debug(f"user input transcribed | transcript: \"{transcript}\"")
    
    # Conversation Item Added - Log both user and agent conversation items
    @assistant.on("conversation_item_added")
    def _on_conversation_item_added(ev):
        # Log conversation items (includes agent responses)
        item = ev.item if hasattr(ev, 'item') else ev
        role = getattr(item, 'role', 'unknown') if hasattr(item, 'role') else 'unknown'
        content = getattr(item, 'content', str(item)) if hasattr(item, 'content') else str(item)
        
        # Extract text content if it's a list of content parts
        if isinstance(content, list):
            text_parts = []
            for part in content:
                if hasattr(part, 'text'):
                    text_parts.append(part.text)
                elif isinstance(part, str):
                    text_parts.append(part)
            content = ' '.join(text_parts) if text_parts else str(content)
        
        if role == 'assistant':
            logger.debug(f"agent transcript | role: {role} | content: \"{content}\"")
        elif role == 'user':
            logger.debug(f"user transcript (committed) | role: {role} | content: \"{content}\"")
        else:
            logger.debug(f"conversation item added | role: {role} | content: \"{content}\"")
    
    # Speech Created - Log when agent speech is created
    @assistant.on("speech_created")
    def _on_speech_created(ev):
        # Log when TTS speech is created
        speech = ev.speech if hasattr(ev, 'speech') else ev
        source = getattr(speech, 'source', 'unknown') if hasattr(speech, 'source') else 'unknown'
        logger.debug(f"agent speech created | source: {source}")
    
    # Cancel inactivity timer when tools are being used (active conversation)
    @assistant.on("function_calls_collected")
    def _on_function_calls_collected(function_calls):
        """Cancel inactivity timer when agent is actively using tools (taking order)"""
        func_names = [fc.function_info.name for fc in function_calls]
        logger.debug(f"🔧 [FUNCTION CALL] LLM calling: {func_names}")
        if agent_instance.inactivity_timer:
            agent_instance.inactivity_timer.cancel()
            logger.debug(f"Inactivity timer cancelled - agent using tools: {func_names}")
    
    await assistant.start(
        room=ctx.room,
        agent=agent_instance,
    )
    print("Assistant started successfully")

    # Set the session in the agent instance
    #agent_instance.set_session(assistant)
    #print(f"Session set in agent: {assistant}")

    await assistant.generate_reply(
        instructions=f"Use Exactly: {greeting_message}"
    )
    
    # NOTE: Inactivity timer only starts AFTER order is sent to kitchen (in create_order function)
    # This allows natural conversation without premature disconnection

    background_audio = BackgroundAudioPlayer(
        # Ambient and thinking sounds disabled - no background noise during calls
        #ambient_sound=AudioConfig(BuiltinAudioClip.RESTAURANT_AMBIENCE, volume=0.8),
        #thinking_sound=[
        #    AudioConfig(BuiltinAudioClip.KEYBOARD_TYPING, volume=0.5),
        #],
    )

    await background_audio.start(
        room=ctx.room, 
        agent_session=assistant)

    
    ctx.add_shutdown_callback(log_final_usage)

    disconnect_event = asyncio.Event()
    @ctx.room.on("disconnected")
    def on_room_disconnect(*args):
        disconnect_event.set()

    try:
        await disconnect_event.wait()
    finally:
        if userdata.livekit_api:
            await userdata.livekit_api.aclose()
            userdata.livekit_api = None

if __name__ == "__main__":
    agents.cli.run_app(
        agents.WorkerOptions(
            entrypoint_fnc=entrypoint,
        )   
    )