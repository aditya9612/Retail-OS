from datetime import datetime, date
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

from app.schemas._decimal import OptionalQuantityDecimal, QuantityDecimal


class ReorderPredictionItem(BaseModel):
    product_id: int
    product_name: str
    sku: Optional[str] = None
    store_id: int
    current_stock: QuantityDecimal
    min_stock_level: int
    reorder_level: int
    daily_run_rate: float
    estimated_runout_days: Optional[float] = None
    pending_order_qty: QuantityDecimal = Decimal("0")
    recommended_order: QuantityDecimal
    urgency: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]

    model_config = ConfigDict(from_attributes=True)


class DemandForecastResponse(BaseModel):
    product_id: int
    product_name: str
    sku: Optional[str] = None
    period_days: int
    total_sold: QuantityDecimal
    daily_average: float
    forecast_next_7_days: float
    forecast_next_30_days: float
    trend: Literal["increasing", "stable", "decreasing"]

    model_config = ConfigDict(from_attributes=True)


class BestSellerItem(BaseModel):
    product_id: int
    product_name: str
    sku: Optional[str] = None
    quantity_sold: QuantityDecimal
    total_revenue: float
    current_stock: OptionalQuantityDecimal = None

    model_config = ConfigDict(from_attributes=True)


class CustomerPatternResponse(BaseModel):
    customer_id: int
    customer_name: Optional[str] = None
    phone: Optional[str] = None
    order_count: int
    total_spent: float
    average_order_value: float
    preferred_day: Optional[str] = None
    preferred_category: Optional[str] = None
    last_purchase_date: Optional[datetime] = None
    days_since_last_purchase: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class OfferRecommendationItem(BaseModel):
    type: Literal["loyalty", "upsell", "welcome", "winback", "category_affinity"]
    message: str
    discount_type: Literal["percentage", "fixed"]
    discount_value: float
    coupon_code: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class FrequentlyBoughtTogetherItem(BaseModel):
    product_id: int
    product_name: str
    sku: Optional[str] = None
    co_occurrence_count: int
    correlation_percentage: float

    model_config = ConfigDict(from_attributes=True)


class CustomerChurnRiskItem(BaseModel):
    customer_id: int
    customer_name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    last_purchase_date: Optional[datetime] = None
    days_inactive: int
    total_orders: int
    total_spent: float
    risk_level: Literal["CRITICAL", "HIGH", "MEDIUM"]
    recommended_action: str

    model_config = ConfigDict(from_attributes=True)


class SlowMovingStockItem(BaseModel):
    product_id: int
    product_name: str
    sku: Optional[str] = None
    store_id: int
    current_stock: QuantityDecimal
    stock_value: float
    quantity_sold_in_period: QuantityDecimal
    days_since_last_sold: Optional[int] = None
    recommended_discount_percent: int

    model_config = ConfigDict(from_attributes=True)


class AIChatQueryRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=500, description="Natural language retail question")
    store_id: Optional[int] = Field(None, gt=0, description="Optional store context")


class AIChatQueryResponse(BaseModel):
    query: str
    intent: str
    answer: str
    speech_text: Optional[str] = Field(None, description="Clean spoken text formatted specifically for Text-to-Speech (TTS)")
    data: Optional[Dict[str, Any]] = None
    suggested_actions: List[str] = []

    model_config = ConfigDict(from_attributes=True)


class AIVoiceQueryRequest(BaseModel):
    query: Optional[str] = Field(None, max_length=1000, description="Speech text recognized from microphone or typed query")
    audio_base64: Optional[str] = Field(None, description="Optional raw Base64 audio recorded directly from microphone")
    audio_mime_type: Optional[str] = Field(default="audio/webm", description="MIME type of recorded audio (e.g. audio/webm, audio/wav, audio/mp4)")
    store_id: Optional[int] = Field(None, ge=1, description="Optional store context")
    language: Optional[str] = Field(default="mr-IN", description="Preferred spoken language code (e.g. mr-IN, hi-IN, en-IN)")

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "query": "What are today's total sales?",
                "language": "en-IN",
            }
        }
    )


class AIVoiceQueryResponse(BaseModel):
    query: str
    intent: str
    answer: str
    speech_text: str = Field(..., description="Clean, natural voice speech script ready for speaker playback")
    language: str = Field(default="mr-IN", description="Language used for speech response")
    data: Optional[Dict[str, Any]] = None
    suggested_actions: List[str] = []

    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "query": "What are today's total sales?",
                "intent": "today_sales",
                "answer": "Today's Sales & Collection Report:\n\n- Total sales today: Rs. 0.00\n- Completed orders: 0 orders",
                "speech_text": "Today's total sales are zero rupees with zero completed orders.",
                "language": "en-IN",
                "data": {
                    "sales_amount": 0.0,
                    "order_count": 0
                },
                "suggested_actions": [
                    "View daily sales report",
                    "Check cashier drawer closing status"
                ]
            }
        }
    )


