from dotenv import load_dotenv
from livekit import agents
from livekit.agents import AgentSession, Agent, MetricsCollectedEvent, RoomInputOptions  # <-- added RoomInputOptions
from livekit.agents import function_tool, RunContext, metrics
import os
from livekit.plugins import (
    openai,
    elevenlabs,
    deepgram,
    silero,
    noise_cancellation
)
import uuid
from square.core.api_error import ApiError
from decimal import Decimal
from livekit.rtc import AudioProcessingModule
from livekit.plugins.turn_detector.english import EnglishModel
from square import Square
from square.environment import SquareEnvironment
from prompt import PROMPT
from typing import Literal, Optional, List
from pydantic import BaseModel, ConfigDict

class BasePriceMoney(BaseModel):
    amount: float
    currency: Literal["CAD"]
    model_config = ConfigDict(extra="forbid")        # ← forbids unknown properties

class OrderItem(BaseModel):
    quantity: str
    item_type: Literal["ITEM"]
    name: str
    note: Optional[str] = None
    base_price_money: BasePriceMoney
    model_config = ConfigDict(extra="forbid")


load_dotenv()

square_client = Square(
    environment=SquareEnvironment.PRODUCTION,
    token=os.getenv("PRODUCTION_SQUARE_API_KEY")
)

def create_order(line_items: list, price: int):
    """
    Creates an order with a single line item and PICKUP fulfillment.
    """
    try:
        response = square_client.orders.create(
            order={
                "location_id": "LSC6WEF881CTN",
                "line_items": line_items,
                 "fulfillments": [
                    {
                        "state": "PROPOSED",
                        "type": "PICKUP",
                        "pickup_details": {
                            "schedule_type": "ASAP",
                        }
                    }
                ]
            }
        )
        order = response.order
    
        """
        Captures a payment for the given order using a card nonce.
        In production, `source_id` must come from your Web Payments SDK on the client.
        Here we use a sandbox nonce for testing.
        """
        
        res = square_client.payments.create(
            source_id="CASH",
            idempotency_key=str(uuid.uuid4()),
            amount_money={"amount": price, "currency": "CAD"},
            cash_details={
                "buyer_supplied_money": {
                    "amount": price,
                    "currency": "CAD"
                }
            },
            order_id=order.id,
            location_id="LSC6WEF881CTN",
        )
        print(f"Payment captured: {res.payment.id}")
        return res
    
    except ApiError as e:
        print("Order creation failed:", e.errors)
        raise

@function_tool(
    name="execute_order_upon_confirmation",
    description="Execute order on confirmation; returns validated list of OrderItem."
)
async def execute_order_upon_confirmation(
    context: RunContext,
    order_items: List[OrderItem]
) -> None:
    context.session.generate_reply(instructions="Use Exactly: Alright, I am sending the order to the kitchen. Thank you for your order!")

    # 1) Build the line_items list of dicts in the Square shape
    line_items_payload = []
    total_amount_cents = 0  # Square expects integer cents

    for item in order_items:
        qty = int(item.quantity)
        unit_amount = int(Decimal(item.base_price_money.amount) * 100)  # e.g. 12.50 → 1250 cents

        # accumulate total price (qty × unit amount)
        total_amount_cents += qty * unit_amount

        li = {
            "name": item.name,
            "quantity": str(qty),
            "base_price_money": {
                "amount": unit_amount,
                "currency": item.base_price_money.currency
            }
        }

        # Square’s Orders API doesn’t natively support a “note” field on line items,
        # but if you’ve extended it or use metadata, you could attach it like this:
        if item.note:
            li["note"] = item.note
        line_items_payload.append(li)

    # 2) Call your existing create_order helper
    try:
        payment_response = create_order(
            line_items=line_items_payload,
            price=total_amount_cents
        )
        
    except Exception as e:
        # bubble up or handle
        context.session.generate_reply(f"Sorry, something went wrong creating your order: {e}")
        return

class OptimizedAssistant(Agent):
    def __init__(self) -> None:
        response = square_client.catalog.list()  # List all catalog objects
        structured_lines = []
        for obj in response:
            # We only care about ITEM objects 
            if obj.type == "ITEM":
                # Extract the item's name and description
                name = obj.item_data.name
                description = obj.item_data.description or ""

                # Assume first variation holds the base price
                variation = obj.item_data.variations[0].item_variation_data
                # Convert cents to dollars (Square uses minor currency units)
                price = variation.price_money.amount

                # Build a structured line
                structured_lines.append(
                    f"Name: {name}, Description: {description}, Price: ${int(price/100)}"
                )

        super().__init__(instructions=PROMPT.replace("[AUGMENTED_PART]", "\n".join(structured_lines)), tools=[execute_order_upon_confirmation])
        self.cached_responses = {
            "hours": "We're open Monday through Thursday from 11 AM to 10 PM, Friday and Saturday from 11 AM to 11 PM, and Sunday from noon to 9 PM.",
            "reservation": "I'd be happy to help with your reservation. How many people will be dining with us, and what day and time were you thinking?",
            "menu": "Our menu features signature gourmet pizzas including Truffle Temptation, Fiery Mediterranean, and Tokyo Umami. Would you like to hear more about any of these?",
            "parking": "We offer free parking in our restaurant lot.",
        }

        self.last_utterance_end = 0
        self.processing_start = 0

async def entrypoint(ctx: agents.JobContext):
    usage_collector = metrics.UsageCollector()
    
    await ctx.connect()

    # Optional: local WebRTC audio processing
    apm = AudioProcessingModule(
        echo_cancellation=True,
        noise_suppression=True,   # <-- enable WebRTC noise suppression (fallback)
        high_pass_filter=True,
        auto_gain_control=True,
    )

    print("Preloading models...")
    vad = silero.VAD.load()
    turn_detector = EnglishModel()
    print("Models loaded successfully")

    session = AgentSession(
        stt=deepgram.STT(
            model="nova-3",
            language="en",
            interim_results=True,
            smart_format=True,
        ),
        llm=openai.LLM(
            model="gpt-4o-mini",
            temperature=0.2,
        ),
        tts=elevenlabs.TTS(
            model="eleven_flash_v2_5",
            voice_id="FGY2WhTYpPnrIDTdsKH5",
            language="en"
        ),
        vad=vad,
        turn_detection=turn_detector,
        min_endpointing_delay=0.2,
    )

    # @session.on("metrics_collected")
    # def _on_metrics_collected(ev: MetricsCollectedEvent):
    #     metrics.log_metrics(ev.metrics)
    #     usage_collector.collect(ev.metrics)

    #     if hasattr(ev.metrics, 'eou') and hasattr(ev.metrics, 'llm') and hasattr(ev.metrics, 'tts'):
    #         total_latency = (
    #             ev.metrics.eou.end_of_utterance_delay +
    #             ev.metrics.llm.ttft +
    #             ev.metrics.tts.ttfb
    #         )
    #         print(f"Total conversation latency: {total_latency:.2f} seconds")


    async def log_final_usage():
        summary = usage_collector.get_summary()
        print(f"Session Usage Summary: {summary}")

    ctx.add_shutdown_callback(log_final_usage)

    # **Here we enable LiveKit Cloud’s enhanced noise cancellation (BVC)**
    await session.start(
        room=ctx.room,
        agent=OptimizedAssistant(),
        room_input_options=RoomInputOptions(
            noise_cancellation=noise_cancellation.BVCTelephony(),  # <-- BVCTelephony plugin enabled for active noise cancellation optimized for telephony applications
        ),
    )

    await session.generate_reply(
        instructions="Use Exactly: Welcome to Gourmet Fusion! This is Luna. How may I help you today?"
    )

if __name__ == "__main__":
    agents.cli.run_app(
        agents.WorkerOptions(entrypoint_fnc=entrypoint)
    )
