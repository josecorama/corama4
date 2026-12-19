"""Structured record for one Public Notice Illinois search result."""
from datetime import date, datetime, timezone
from typing import List, Optional

from pydantic import BaseModel, Field


class PublicNotice(BaseModel):
    notice_id: str = Field(description="Site record ID (the ID= query parameter)")
    title: str = Field(description="First line of the public result excerpt")
    newspaper: str
    publication_date: Optional[date] = None
    city: str = ""
    county: str = ""
    snippet: str = Field(description="Public ~300-character excerpt shown in the result list")
    detail_url: str = Field(description="Direct Details.aspx link with SID/ID")
    keywords: List[str] = Field(default_factory=list, description="Search phrases that returned this notice")
    also_published: List[dict] = Field(default_factory=list,
                                       description="Same notice text in other newspapers: notice_id, newspaper, detail_url")
    full_text: str = ""
    captcha_required: bool = False
    issuing_entity: str = ""
    entity_type: str = ""
    registry_code: str = ""
    official_website: str = ""
    official_bids_url: str = ""
    source: str = "publicnoticeillinois.com"
    scraped_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
