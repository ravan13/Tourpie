from sqlalchemy import Column, Integer, String, Float, ForeignKey, Date, DateTime, Text, Enum, Boolean, Index, UniqueConstraint, Numeric, text
from sqlalchemy.orm import relationship
from .database import Base
import datetime
import enum

class UserRole(enum.Enum):
    USER = "user"
    ADMIN = "admin"
    AGENCY = "agency"

class AgencyApplicationStatus(enum.Enum):
    PENDING = "pending_verification"
    APPROVED = "approved"
    REJECTED = "rejected"

class AgencyStatus(enum.Enum):
    PENDING = "pending"
    ACTIVE = "active"
    REJECTED = "rejected"
    SUSPENDED = "suspended"
    DELETED = "deleted"

class BookingStatus(str, enum.Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    PAYMENT_PENDING = "payment_pending"
    CONFIRMED = "confirmed"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    REFUND_REQUESTED = "refund_requested"
    REFUNDED = "refunded"
    DISPUTED = "disputed"

class MessageSenderRole(str, enum.Enum):
    USER = "user"
    AGENCY = "agency"
    ADMIN = "admin"

class AgencySubscriptionStatus(str, enum.Enum):
    TRIAL = "trial"
    ACTIVE = "active"
    EXPIRED = "expired"
    SUSPENDED = "suspended"

class NotificationType(str, enum.Enum):
    BOOKING = "booking"
    MESSAGE = "message"
    SYSTEM = "system"

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    full_name = Column(String)
    role = Column(Enum(UserRole), default=UserRole.USER)
    agency_id = Column(Integer, ForeignKey("agencies.id"), nullable=True, index=True)
    admin_2fa_code_hash = Column(String, nullable=True)
    admin_2fa_expires_at = Column(DateTime, nullable=True)
    admin_2fa_sent_at = Column(DateTime, nullable=True)
    admin_2fa_rate_window_start = Column(DateTime, nullable=True)
    admin_2fa_rate_count = Column(Integer, default=0)
    phone_number = Column(String, nullable=True, index=True)
    country = Column(String, nullable=True)
    preferred_language = Column(String, nullable=True)
    preferred_currency = Column(String, nullable=True)
    time_zone = Column(String, nullable=True)
    avatar_url = Column(Text, nullable=True)
    auth_provider = Column(String, default="email")
    is_verified = Column(Boolean, default=False)
    is_email_verified = Column(Boolean, default=False)
    is_phone_verified = Column(Boolean, default=False)
    onboarding_completed = Column(Boolean, default=False)
    preferred_destinations = Column(Text, nullable=True)
    budget_range = Column(String, nullable=True)
    travel_style = Column(String, nullable=True)
    interests = Column(Text, nullable=True)
    verification_code = Column(String, nullable=True)
    verification_code_hash = Column(String, nullable=True)
    verification_expires_at = Column(DateTime, nullable=True)
    verification_sent_at = Column(DateTime, nullable=True)
    verification_rate_window_start = Column(DateTime, nullable=True)
    verification_rate_count = Column(Integer, default=0)
    email_verification_token_hash = Column(String, nullable=True)
    email_verification_token_expires_at = Column(DateTime, nullable=True)
    phone_verification_code_hash = Column(String, nullable=True)
    phone_verification_expires_at = Column(DateTime, nullable=True)
    phone_verification_sent_at = Column(DateTime, nullable=True)
    phone_verification_rate_window_start = Column(DateTime, nullable=True)
    phone_verification_rate_count = Column(Integer, default=0)
    pending_email = Column(String, nullable=True, index=True)
    email_change_token_hash = Column(String, nullable=True)
    email_change_token_expires_at = Column(DateTime, nullable=True)
    email_change_sent_at = Column(DateTime, nullable=True)
    email_change_rate_window_start = Column(DateTime, nullable=True)
    email_change_rate_count = Column(Integer, default=0)
    password_reset_token_hash = Column(String, nullable=True)
    password_reset_expires_at = Column(DateTime, nullable=True)
    password_reset_sent_at = Column(DateTime, nullable=True)
    password_reset_rate_window_start = Column(DateTime, nullable=True)
    password_reset_rate_count = Column(Integer, default=0)
    is_banned = Column(Boolean, default=False)
    banned_until = Column(DateTime, nullable=True)
    banned_reason = Column(Text, nullable=True)
    last_login_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    bookings = relationship("Booking", back_populates="user")
    reviews = relationship("Review", back_populates="user")
    agency = relationship("Agency", back_populates="users")
    agency_applications = relationship("AgencyApplication", back_populates="user", foreign_keys="AgencyApplication.user_id")
    favorites = relationship("Favorite", back_populates="user", cascade="all, delete-orphan")
    notifications = relationship("Notification", back_populates="user", cascade="all, delete-orphan")
    # Referential-integrity policy (§9, §10a): conversations carry dispute
    # evidence and are retained — no ORM ``delete-orphan`` (approved DB rule is
    # RESTRICT). The database is authoritative; the app archives at most.
    conversations = relationship("Conversation", back_populates="user")
    sessions = relationship("UserSession", back_populates="user", cascade="all, delete-orphan")

class UserSession(Base):
    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True)
    session_id = Column(String, unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    auth_provider = Column(String, nullable=True)
    device_label = Column(String, nullable=True)
    user_agent = Column(Text, nullable=True)
    ip_address = Column(String, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)
    last_seen_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)
    expires_at = Column(DateTime, nullable=True, index=True)
    revoked_at = Column(DateTime, nullable=True, index=True)

    user = relationship("User", back_populates="sessions")

class Agency(Base):
    __tablename__ = "agencies"

    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, index=True, nullable=False)
    description = Column(Text)
    website = Column(String)
    contact_email = Column(String)
    phone_number = Column(String, nullable=True, index=True)
    country = Column(String, nullable=True)
    office_address = Column(String, nullable=True)
    tax_vat_info = Column(String, nullable=True)
    status = Column(String, default=AgencyStatus.PENDING.value)
    subscription_status = Column(Enum(AgencySubscriptionStatus, native_enum=False), default=AgencySubscriptionStatus.TRIAL)
    custom_trip_requests_enabled = Column(Boolean, default=False)
    countries_served = Column(Text, nullable=True)
    cities_served = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    
    packages = relationship("Package", back_populates="agency")
    users = relationship("User", back_populates="agency")
    applications = relationship("AgencyApplication", back_populates="agency")
    availability_entries = relationship("AgencyAvailability", back_populates="agency", cascade="all, delete-orphan")
    team_members = relationship("AgencyTeamMember", back_populates="agency", cascade="all, delete-orphan")

class AgencyApplication(Base):
    __tablename__ = "agency_applications"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    agency_id = Column(Integer, ForeignKey("agencies.id"), nullable=True)

    agency_name = Column(String, nullable=False)
    company_email = Column(String, nullable=False)
    phone_number = Column(String, nullable=False)
    country = Column(String, nullable=False)
    office_address = Column(String, nullable=False)
    website = Column(String, nullable=True)
    tax_vat_info = Column(String, nullable=False)

    business_license_path = Column(String, nullable=True)
    tourism_certificate_path = Column(String, nullable=True)
    id_verification_path = Column(String, nullable=True)

    status = Column(Enum(AgencyApplicationStatus), default=AgencyApplicationStatus.PENDING)
    rejection_reason = Column(Text, nullable=True)
    submitted_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    reviewed_at = Column(DateTime, nullable=True)
    reviewed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    user = relationship("User", foreign_keys=[user_id], back_populates="agency_applications")
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_user_id])
    agency = relationship("Agency", back_populates="applications")

class Package(Base):
    __tablename__ = "packages"

    id = Column(Integer, primary_key=True)
    title = Column(String, index=True, nullable=False)
    description = Column(Text)
    price = Column(Float, nullable=False, index=True)
    status = Column(String, default="active", index=True, nullable=False)
    pricing_mode = Column(String, default="auto")
    base_currency = Column(String, default="USD")
    prices = Column(Text, nullable=True)
    destination = Column(String, index=True)
    country = Column(String, index=True, nullable=True)
    city = Column(String, index=True, nullable=True)
    region = Column(String, index=True, nullable=True)
    package_type = Column(String, index=True, nullable=True)
    hotel_rating = Column(Integer, index=True, nullable=True)
    transportation_type = Column(String, index=True, nullable=True)
    duration_days = Column(Integer)
    capacity = Column(Integer)
    start_date = Column(Date, nullable=True, index=True)
    end_date = Column(Date, nullable=True, index=True)
    archived_at = Column(DateTime, nullable=True, index=True)
    image_url = Column(String)
    images = Column(Text)
    highlights = Column(Text)
    included_services = Column(Text, nullable=True)
    excluded_services = Column(Text, nullable=True)
    category = Column(String, index=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), index=True)
    # Optional link to the canonical destination catalog (Sprint 4). Nullable and
    # never back-filled here: the legacy ``destination``/``country``/``city``/
    # ``region`` text columns above stay authoritative, so search and existing
    # rows are unaffected until a deliberate, separate back-fill runs.
    destination_id = Column(Integer, ForeignKey("destinations.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True, nullable=False)
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    agency = relationship("Agency", back_populates="packages")
    bookings = relationship("Booking", back_populates="package")
    reviews = relationship("Review", back_populates="package")
    availability_entries = relationship(
        "PackageAvailability", back_populates="package", cascade="all, delete-orphan"
    )

class PackageAvailability(Base):
    """Per-date operational availability for a single package.

    Mirrors ``AgencyAvailability`` (``is_blocked`` / ``capacity_override``) but is
    scoped to one package instead of a whole agency, so a package can block
    individual dates or override its baseline ``Package.capacity`` on them. The
    unique ``(package_id, date)`` index keeps at most one entry per package/day.
    """

    __tablename__ = "package_availability"
    __table_args__ = (
        Index("uq_package_availability_package_date", "package_id", "date", unique=True),
    )

    id = Column(Integer, primary_key=True)
    package_id = Column(Integer, ForeignKey("packages.id"), index=True, nullable=False)
    date = Column(Date, index=True, nullable=False)
    is_blocked = Column(Boolean, default=False)
    capacity_override = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    updated_at = Column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc),
    )

    package = relationship("Package", back_populates="availability_entries")

class PackageStatusLog(Base):
    __tablename__ = "package_status_logs"

    id = Column(Integer, primary_key=True)
    package_id = Column(Integer, ForeignKey("packages.id"), nullable=False, index=True)
    old_status = Column(String, nullable=True)
    new_status = Column(String, nullable=False)
    reason = Column(String, nullable=True)
    changed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    package = relationship("Package")
    changed_by = relationship("User", foreign_keys=[changed_by_user_id])

class CommunityPost(Base):
    __tablename__ = "community_posts"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String, nullable=False)
    body = Column(Text, nullable=False)
    tag = Column(String, nullable=True, index=True)
    kind = Column(String, default="story")
    image_url = Column(String, nullable=True)
    images = Column(Text, nullable=True)
    likes_count = Column(Integer, default=0)
    comments_count = Column(Integer, default=0)
    shares_count = Column(Integer, default=0)
    is_hidden = Column(Boolean, default=False)
    status = Column(String, default="approved", index=True)
    moderation_note = Column(Text, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    reviewed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    user = relationship("User", foreign_keys=[user_id])
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_user_id])
    comments = relationship("CommunityComment", back_populates="post", cascade="all, delete-orphan")
    likes = relationship("CommunityPostLike", back_populates="post", cascade="all, delete-orphan")
    bookmarks = relationship("CommunityPostBookmark", back_populates="post", cascade="all, delete-orphan")

class CommunityComment(Base):
    __tablename__ = "community_comments"

    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey("community_posts.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    body = Column(Text, nullable=False)
    is_hidden = Column(Boolean, default=False)
    status = Column(String, default="approved", index=True)
    moderation_note = Column(Text, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    reviewed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    post = relationship("CommunityPost", back_populates="comments")
    user = relationship("User", foreign_keys=[user_id])
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_user_id])

class CommunityPostLike(Base):
    __tablename__ = "community_post_likes"
    __table_args__ = (Index("uq_community_post_likes_post_user", "post_id", "user_id", unique=True),)

    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey("community_posts.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    post = relationship("CommunityPost", back_populates="likes")

class CommunityPostBookmark(Base):
    __tablename__ = "community_post_bookmarks"
    __table_args__ = (Index("uq_community_post_bookmarks_post_user", "post_id", "user_id", unique=True),)

    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey("community_posts.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    post = relationship("CommunityPost", back_populates="bookmarks")

class BlogArticle(Base):
    __tablename__ = "blog_articles"

    id = Column(Integer, primary_key=True)
    slug = Column(String, unique=True, index=True, nullable=False)
    title = Column(String, nullable=False)
    excerpt = Column(Text, nullable=False)
    content = Column(Text, nullable=False)
    title_i18n = Column(Text, nullable=True)
    excerpt_i18n = Column(Text, nullable=True)
    content_i18n = Column(Text, nullable=True)
    category = Column(String, index=True, nullable=True)
    author_name = Column(String, nullable=True)
    cover_image_url = Column(String, nullable=True)
    reading_minutes = Column(Integer, default=6)
    published_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    is_published = Column(Boolean, default=True)

class NewsletterSubscriber(Base):
    __tablename__ = "newsletter_subscribers"

    id = Column(Integer, primary_key=True)
    email = Column(String, unique=True, index=True, nullable=False)
    language = Column(String, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

class ModerationLog(Base):
    __tablename__ = "moderation_logs"

    id = Column(Integer, primary_key=True)
    entity_type = Column(String, index=True, nullable=False)
    entity_id = Column(Integer, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    reporter_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    reason = Column(String, nullable=False)
    note = Column(Text, nullable=True)
    action = Column(String, default="hidden")
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    reviewed_at = Column(DateTime, nullable=True)
    reviewed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    user = relationship("User", foreign_keys=[user_id])
    reporter = relationship("User", foreign_keys=[reporter_user_id])
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_user_id])

class Booking(Base):
    __tablename__ = "bookings"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    package_id = Column(Integer, ForeignKey("packages.id"), index=True)
    booking_date = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    travel_date = Column(DateTime)
    number_of_people = Column(Integer)
    total_price = Column(Float)
    currency = Column(String, nullable=True)
    offered_total_price = Column(Float, nullable=True)
    additional_requests = Column(Text, nullable=True)
    more_info_message = Column(Text, nullable=True)
    offer_message = Column(Text, nullable=True)
    offer_sent_at = Column(DateTime, nullable=True)
    payment_status = Column(String, default="none")
    payment_reference = Column(String, nullable=True)
    status = Column(String, default=BookingStatus.PENDING.value)
    accepted_at = Column(DateTime, nullable=True)
    confirmed_at = Column(DateTime, nullable=True)
    rejected_at = Column(DateTime, nullable=True)

    user = relationship("User", back_populates="bookings")
    package = relationship("Package", back_populates="bookings")

class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (Index("uq_reviews_user_package", "user_id", "package_id", unique=True),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    package_id = Column(Integer, ForeignKey("packages.id"), index=True)
    rating = Column(Integer)
    comment = Column(Text)
    is_hidden = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    user = relationship("User", back_populates="reviews")
    package = relationship("Package", back_populates="reviews")

class AgencyAvailability(Base):
    __tablename__ = "agency_availability"
    __table_args__ = (Index("uq_agency_availability_agency_date", "agency_id", "date", unique=True),)

    id = Column(Integer, primary_key=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), index=True, nullable=False)
    date = Column(Date, index=True, nullable=False)
    is_blocked = Column(Boolean, default=False)
    capacity_override = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc))

    agency = relationship("Agency", back_populates="availability_entries")

class AgencyTeamMember(Base):
    __tablename__ = "agency_team_members"
    __table_args__ = (Index("uq_agency_team_members_agency_email", "agency_id", "email", unique=True),)

    id = Column(Integer, primary_key=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), index=True, nullable=False)
    email = Column(String, index=True, nullable=False)
    full_name = Column(String, nullable=True)
    role = Column(String, default="staff")
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    agency = relationship("Agency", back_populates="team_members")

class Favorite(Base):
    __tablename__ = "favorites"
    __table_args__ = (Index("uq_favorites_user_package", "user_id", "package_id", unique=True),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    package_id = Column(Integer, ForeignKey("packages.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    user = relationship("User", back_populates="favorites")
    package = relationship("Package")

class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), nullable=False, index=True)
    package_id = Column(Integer, ForeignKey("packages.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    user = relationship("User", back_populates="conversations")
    agency = relationship("Agency")
    package = relationship("Package")
    # Policy §9/§10g: messages are dispute evidence and are retained — the DB
    # rule is RESTRICT, so the ORM must not delete-orphan them.
    messages = relationship("Message", back_populates="conversation")

class Message(Base):
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False, index=True)
    sender_role = Column(Enum(MessageSenderRole), nullable=False)
    sender_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    conversation = relationship("Conversation", back_populates="messages")
    sender_user = relationship("User")

class Notification(Base):
    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    type = Column(Enum(NotificationType), default=NotificationType.SYSTEM)
    title = Column(String, nullable=False)
    body = Column(Text, nullable=True)
    link_url = Column(String, nullable=True)
    is_read = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    user = relationship("User", back_populates="notifications")

class AuthDeliveryLog(Base):
    __tablename__ = "auth_delivery_logs"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    channel = Column(String, nullable=False, index=True)
    purpose = Column(String, nullable=False, index=True)
    recipient = Column(String, nullable=False)
    provider = Column(String, nullable=True)
    status = Column(String, nullable=False, index=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    user = relationship("User", foreign_keys=[user_id])

class TripRequestStatus(str, enum.Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    SUBMITTED = "submitted"
    SEARCHING_AGENCIES = "searching_agencies"
    RECEIVING_OFFERS = "receiving_offers"
    COMPARING_OFFERS = "comparing_offers"
    ACCEPTED = "accepted"
    COMPLETED = "completed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    ARCHIVED = "archived"

class TripDestinationType(str, enum.Enum):
    ANY = "any"
    COUNTRY = "country"
    CITY = "city"

class TripBudgetFlexibility(str, enum.Enum):
    FIXED = "fixed"
    FLEX_10 = "flexible_10"
    FLEX_20 = "flexible_20"
    NO_LIMIT = "no_budget_limit"

class TripOfferStatus(str, enum.Enum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"

class TripPriceDifferenceReason(str, enum.Enum):
    BETTER_HOTEL = "better_hotel"
    DIRECT_FLIGHT = "direct_flight"
    PRIVATE_TRANSFER = "private_transfer"
    TRAVEL_INSURANCE_INCLUDED = "travel_insurance_included"
    VISA_INCLUDED = "visa_included"
    LUXURY_ROOM = "luxury_room"
    PREMIUM_RESORT = "premium_resort"
    EXTRA_ACTIVITIES = "extra_activities"
    PEAK_SEASON_PRICING = "peak_season_pricing"
    OTHER = "other"

class TripRequest(Base):
    __tablename__ = "trip_requests"

    id = Column(Integer, primary_key=True)
    request_code = Column(String, unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    destination = Column(String, nullable=True, index=True)
    destination_type = Column(Enum(TripDestinationType, native_enum=False), default=TripDestinationType.ANY, index=True)
    country = Column(String, nullable=True, index=True)
    city = Column(String, nullable=True, index=True)

    start_date = Column(Date, nullable=True, index=True)
    end_date = Column(Date, nullable=True, index=True)
    flexible_dates = Column(Boolean, default=False)
    duration = Column(Integer, nullable=True)

    adults = Column(Integer, default=1)
    children = Column(Integer, default=0)

    ideal_budget = Column(Float, nullable=True)
    max_budget = Column(Float, nullable=True)
    budget_currency = Column(String, nullable=False, default="USD")
    budget = Column(Float, nullable=True)
    currency = Column(String, nullable=True)
    budget_flexibility = Column(Enum(TripBudgetFlexibility, native_enum=False), default=TripBudgetFlexibility.FIXED)

    hotel_stars = Column(Integer, nullable=True)
    meal_type = Column(String, nullable=True)
    meal_preference = Column(String, nullable=True)
    transportation = Column(String, nullable=True)
    flight_included = Column(Boolean, default=False)
    transfer_included = Column(Boolean, default=False)
    visa_assistance = Column(Boolean, default=False)
    visa_required = Column(Boolean, default=False)
    travel_insurance = Column(Boolean, default=False)
    travel_style = Column(String, nullable=True)
    preferred_airline = Column(String, nullable=True)
    accommodation_preferences = Column(Text, nullable=True)
    activities_interests = Column(Text, nullable=True)
    special_notes = Column(Text, nullable=True)
    special_requirements = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)
    attachments = Column(Text, nullable=True)

    offer_expiration_hours = Column(Integer, default=48)
    expires_at = Column(DateTime, nullable=True, index=True)

    status = Column(Enum(TripRequestStatus, native_enum=False), default=TripRequestStatus.DRAFT, index=True)
    submitted_at = Column(DateTime, nullable=True)
    archived_at = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc))

    user = relationship("User")
    matches = relationship("TripRequestAgencyMatch", back_populates="trip_request", cascade="all, delete-orphan")
    # Policy §7/§10e: offers must not vanish silently — DB rule is RESTRICT, so
    # the ORM must not delete-orphan them with the request.
    offers = relationship("TripOffer", back_populates="trip_request")

class MatchAgencyStatus(str, enum.Enum):
    PENDING = "pending"
    VIEWED = "viewed"
    INTERESTED = "interested"
    REJECTED = "rejected"
    OFFERED = "offered"


class TripRequestAgencyMatch(Base):
    __tablename__ = "trip_request_agency_matches"
    __table_args__ = (UniqueConstraint("trip_request_id", "agency_id", name="uq_trip_request_agency_match"),)

    id = Column(Integer, primary_key=True)
    trip_request_id = Column(Integer, ForeignKey("trip_requests.id"), nullable=False, index=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), nullable=False, index=True)
    status = Column(String, default="pending", index=True)
    declined_reason = Column(Text, nullable=True)
    viewed_at = Column(DateTime, nullable=True)
    interested_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    trip_request = relationship("TripRequest", back_populates="matches")
    agency = relationship("Agency")

class TripOffer(Base):
    __tablename__ = "trip_offers"
    __table_args__ = (UniqueConstraint("trip_request_id", "agency_id", name="uq_trip_offer_request_agency"),)

    id = Column(Integer, primary_key=True)
    trip_request_id = Column(Integer, ForeignKey("trip_requests.id"), nullable=False, index=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), nullable=False, index=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    total_price = Column(Float, nullable=True)
    price = Column(Float, nullable=True)
    currency = Column(String, nullable=False, default="USD")

    hotel = Column(String, nullable=True)
    hotel_stars = Column(Integer, nullable=True)
    room_type = Column(String, nullable=True)
    meal_plan = Column(String, nullable=True)
    flight_included = Column(Boolean, default=False)
    airport_transfer = Column(Boolean, default=False)
    breakfast_included = Column(Boolean, default=False)
    lunch_included = Column(Boolean, default=False)
    dinner_included = Column(Boolean, default=False)
    insurance = Column(Text, nullable=True)
    flight = Column(Text, nullable=True)
    transfer = Column(Text, nullable=True)
    visa = Column(Text, nullable=True)
    visa_support = Column(String, nullable=True)
    travel_program = Column(Text, nullable=True)
    included_services = Column(Text, nullable=True)
    excluded_services = Column(Text, nullable=True)
    offer_attachments = Column(Text, nullable=True)
    activities = Column(Text, nullable=True)
    offer_description = Column(Text, nullable=True)
    additional_benefits = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)
    expiration_date = Column(Date, nullable=True)

    price_difference_reason = Column(Enum(TripPriceDifferenceReason, native_enum=False), nullable=True)
    price_difference_notes = Column(Text, nullable=True)

    rating = Column(Float, nullable=True)
    reviews_count = Column(Integer, default=0)
    response_time_minutes = Column(Integer, nullable=True)

    expires_at = Column(DateTime, nullable=True, index=True)
    status = Column(Enum(TripOfferStatus, native_enum=False), default=TripOfferStatus.DRAFT, index=True)
    is_bookmarked = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)
    updated_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc))
    submitted_at = Column(DateTime, nullable=True)
    accepted_at = Column(DateTime, nullable=True)
    declined_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    revision_requested_at = Column(DateTime, nullable=True)
    revision_notes = Column(Text, nullable=True)

    trip_request = relationship("TripRequest", back_populates="offers")
    agency = relationship("Agency")
    created_by_user = relationship("User")
    # Policy §7/§10e: keep the message if the offer is ever purged. The DB rule
    # is SET NULL on the nullable ``trip_offer_messages.trip_offer_id``;
    # ``passive_deletes`` makes the database authoritative and stops the ORM from
    # issuing child DELETEs or nullifying the FK itself.
    messages = relationship("TripOfferMessage", back_populates="trip_offer", passive_deletes=True)
    # Policy §7/§10e: a TripBooking must never cascade away with its offer
    # (DB rule RESTRICT), so no ORM ``delete-orphan``.
    booking = relationship("TripBooking", back_populates="trip_offer", uselist=False)

class TripBookingStatus(str, enum.Enum):
    CONFIRMED = "confirmed"
    PAYMENT_PENDING = "payment_pending"
    PAYMENT_RECEIVED = "payment_received"
    PAID = "paid"
    PREPARING = "preparing"
    READY = "ready"
    TRAVELLING = "travelling"
    COMPLETED = "completed"
    REVIEWED = "reviewed"
    CANCELLED = "cancelled"


class TripBookingDocumentStatus(str, enum.Enum):
    PENDING = "pending"
    UPLOADED = "uploaded"
    VIEWED = "viewed"
    APPROVED = "approved"
    REJECTED = "rejected"


class TripBookingDocumentType(str, enum.Enum):
    VOUCHER = "voucher"
    FLIGHT_TICKET = "flight_ticket"
    HOTEL_CONFIRMATION = "hotel_confirmation"
    INSURANCE = "insurance"
    INVOICE = "invoice"
    TRAVEL_PROGRAM = "travel_program"
    VISA_DOCUMENT = "visa_document"
    OTHER = "other"


class TripBookingPaymentStatus(str, enum.Enum):
    WAITING = "waiting_payment"
    SENT = "payment_sent"
    AGENCY_CONFIRMED = "agency_confirmed"
    CUSTOMER_CONFIRMED = "customer_confirmed"
    COMPLETED = "completed"


class TripBooking(Base):
    __tablename__ = "trip_bookings"

    id = Column(Integer, primary_key=True)
    booking_code = Column(String, index=True, unique=True)
    trip_request_id = Column(Integer, ForeignKey("trip_requests.id"), nullable=False, index=True)
    trip_offer_id = Column(Integer, ForeignKey("trip_offers.id"), nullable=False, unique=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), nullable=False, index=True)

    status = Column(Enum(TripBookingStatus, native_enum=False), default=TripBookingStatus.CONFIRMED, index=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)
    accepted_at = Column(DateTime, nullable=True)
    trip_started_at = Column(DateTime, nullable=True)
    trip_completed_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)

    offer_snapshot = Column(Text, nullable=True)
    agreement_snapshot = Column(Text, nullable=True)
    terms_snapshot = Column(Text, nullable=True)

    notes = Column(Text, nullable=True)

    trip_offer = relationship("TripOffer", back_populates="booking")
    trip_request = relationship("TripRequest")
    user = relationship("User")
    agency = relationship("Agency")
    # Policy §8/§10f: every TripBooking child is retained (DB rule RESTRICT), so
    # none of these collections may ORM ``delete-orphan``. The database is
    # authoritative; a genuine purge is a separate controlled operation.
    timeline_events = relationship("TripBookingTimelineEvent", back_populates="booking")
    documents = relationship("TripBookingDocument", back_populates="booking")
    payments = relationship("TripBookingPaymentRecord", back_populates="booking")
    checklist_items = relationship("TripBookingChecklistItem", back_populates="booking")
    review = relationship("TripBookingReview", back_populates="booking", uselist=False)
    messages = relationship("TripBookingMessage", back_populates="booking")


class TripBookingTimelineEvent(Base):
    __tablename__ = "trip_booking_timeline_events"

    id = Column(Integer, primary_key=True)
    booking_id = Column(Integer, ForeignKey("trip_bookings.id"), nullable=False, index=True)
    event_type = Column(String, nullable=False, index=True)
    actor_role = Column(String, nullable=True)
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    booking = relationship("TripBooking", back_populates="timeline_events")
    actor_user = relationship("User")


class TripBookingDocument(Base):
    __tablename__ = "trip_booking_documents"

    id = Column(Integer, primary_key=True)
    booking_id = Column(Integer, ForeignKey("trip_bookings.id"), nullable=False, index=True)
    uploader_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    document_type = Column(Enum(TripBookingDocumentType, native_enum=False), default=TripBookingDocumentType.OTHER, index=True)
    filename = Column(String, nullable=True)
    file_url = Column(Text, nullable=False)
    status = Column(Enum(TripBookingDocumentStatus, native_enum=False), default=TripBookingDocumentStatus.UPLOADED, index=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)
    viewed_at = Column(DateTime, nullable=True)
    reviewed_at = Column(DateTime, nullable=True)

    booking = relationship("TripBooking", back_populates="documents")
    uploader_user = relationship("User", foreign_keys=[uploader_user_id])


class TripBookingPaymentRecord(Base):
    __tablename__ = "trip_booking_payments"

    id = Column(Integer, primary_key=True)
    booking_id = Column(Integer, ForeignKey("trip_bookings.id"), nullable=False, index=True)
    status = Column(Enum(TripBookingPaymentStatus, native_enum=False), default=TripBookingPaymentStatus.WAITING, index=True)
    payment_method = Column(String, nullable=True)
    reference_number = Column(String, nullable=True, index=True)
    amount = Column(Numeric(10, 2), nullable=True)
    currency = Column(String, nullable=True)
    payment_date = Column(DateTime, nullable=True)
    note = Column(Text, nullable=True)
    agency_confirmed_at = Column(DateTime, nullable=True)
    agency_confirmed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    customer_confirmed_at = Column(DateTime, nullable=True)
    customer_confirmed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    booking = relationship("TripBooking", back_populates="payments")
    agency_confirmed_by = relationship("User", foreign_keys=[agency_confirmed_by_user_id])
    customer_confirmed_by = relationship("User", foreign_keys=[customer_confirmed_by_user_id])


class TripBookingChecklistItem(Base):
    __tablename__ = "trip_booking_checklist_items"

    id = Column(Integer, primary_key=True)
    booking_id = Column(Integer, ForeignKey("trip_bookings.id"), nullable=False, index=True)
    label = Column(String, nullable=False)
    is_completed = Column(Boolean, default=False, index=True)
    is_recommended = Column(Boolean, default=False)
    sort_order = Column(Integer, default=0)
    completed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    booking = relationship("TripBooking", back_populates="checklist_items")
    completed_by_user = relationship("User", foreign_keys=[completed_by_user_id])


class TripBookingMessage(Base):
    __tablename__ = "trip_booking_messages"

    id = Column(Integer, primary_key=True)
    booking_id = Column(Integer, ForeignKey("trip_bookings.id"), nullable=False, index=True)
    sender_role = Column(Enum(MessageSenderRole), nullable=False)
    sender_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    content = Column(Text, nullable=False)
    attachment_url = Column(Text, nullable=True)
    is_read = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    booking = relationship("TripBooking", back_populates="messages")
    sender_user = relationship("User", foreign_keys=[sender_user_id])


class TripBookingReview(Base):
    __tablename__ = "trip_booking_reviews"

    id = Column(Integer, primary_key=True)
    booking_id = Column(Integer, ForeignKey("trip_bookings.id"), nullable=False, unique=True, index=True)
    trip_request_id = Column(Integer, ForeignKey("trip_requests.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), nullable=False, index=True)
    rating = Column(Integer, nullable=False)
    comment = Column(Text, nullable=True)
    photos = Column(Text, nullable=True)
    trip_story = Column(Text, nullable=True)
    agency_response = Column(Text, nullable=True)
    agency_response_at = Column(DateTime, nullable=True)
    is_hidden = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    booking = relationship("TripBooking", back_populates="review")
    user = relationship("User")
    agency = relationship("Agency")

class TripOfferMessage(Base):
    __tablename__ = "trip_offer_messages"

    id = Column(Integer, primary_key=True)
    trip_request_id = Column(Integer, ForeignKey("trip_requests.id"), nullable=False, index=True)
    trip_offer_id = Column(Integer, ForeignKey("trip_offers.id"), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    agency_id = Column(Integer, ForeignKey("agencies.id"), nullable=False, index=True)
    sender_role = Column(Enum(MessageSenderRole), nullable=False)
    sender_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    trip_offer = relationship("TripOffer", back_populates="messages")
    user = relationship("User", foreign_keys=[user_id])
    agency = relationship("Agency")
    sender_user = relationship("User", foreign_keys=[sender_user_id])

class TripOfferNotification(Base):
    __tablename__ = "trip_offer_notifications"

    id = Column(Integer, primary_key=True)
    recipient_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    trip_request_id = Column(Integer, ForeignKey("trip_requests.id"), nullable=True, index=True)
    trip_offer_id = Column(Integer, ForeignKey("trip_offers.id"), nullable=True, index=True)
    type = Column(String, default="system", index=True)
    title = Column(String, nullable=False)
    body = Column(Text, nullable=True)
    link_url = Column(String, nullable=True)
    is_read = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    recipient_user = relationship("User", foreign_keys=[recipient_user_id])
    trip_request = relationship("TripRequest")
    trip_offer = relationship("TripOffer")

class OfferComparison(Base):
    __tablename__ = "offer_comparisons"
    __table_args__ = (UniqueConstraint("trip_offer_id", name="uq_offer_comparison_offer"),)

    id = Column(Integer, primary_key=True)
    trip_request_id = Column(Integer, ForeignKey("trip_requests.id"), nullable=False, index=True)
    trip_offer_id = Column(Integer, ForeignKey("trip_offers.id"), nullable=False)
    ideal_budget = Column(Float, nullable=False)
    max_budget = Column(Float, nullable=True)
    offer_price = Column(Float, nullable=False)
    budget_status = Column(String, nullable=False, index=True)
    delta_from_ideal = Column(Float, nullable=True)
    delta_from_max = Column(Float, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), index=True)

    trip_request = relationship("TripRequest")
    trip_offer = relationship("TripOffer")


# --- Destination catalog (Sprint 4) -----------------------------------------
#
# A single self-referential ``destinations`` table models Country / Region /
# City: ``destination_type`` says which, and ``parent_id`` links a region or
# city to its country. Slugs are stable URL identifiers.
#
# Slug uniqueness is intentionally split in two because a plain unique index
# over ``(parent_id, slug)`` does NOT constrain root rows: both SQLite and
# PostgreSQL treat NULLs as distinct, so multiple countries with ``parent_id``
# NULL and the same slug would slip through. We therefore combine:
#   * ``uq_destinations_parent_slug`` - unique ``(parent_id, slug)`` so two
#     children of the *same* parent cannot share a slug (NULL parents ignored);
#   * ``ix_destinations_slug``        - a *partial* unique index on ``slug``
#     restricted to ``parent_id IS NULL`` so root countries stay unique too.
# The partial predicate is provided per dialect (``sqlite_where`` /
# ``postgresql_where``) so ``create_all`` and the Alembic revision agree.


class DestinationType(str, enum.Enum):
    COUNTRY = "country"
    REGION = "region"
    CITY = "city"


class DestinationStatus(str, enum.Enum):
    DRAFT = "draft"
    PUBLISHED = "published"
    HIDDEN = "hidden"
    ARCHIVED = "archived"


class DestinationLocale(str, enum.Enum):
    EN = "en"
    RU = "ru"
    AZ = "az"
    TR = "tr"


class Destination(Base):
    """A country, region or city in the canonical destination catalog.

    ``status`` is the single visibility source (there is no separate
    ``is_hidden`` flag); parent/type consistency (a city/region parent must be a
    country) is validated at the application level, not by a database check.
    """

    __tablename__ = "destinations"
    __table_args__ = (
        Index("uq_destinations_parent_slug", "parent_id", "slug", unique=True),
        Index(
            "ix_destinations_slug",
            "slug",
            unique=True,
            sqlite_where=text("parent_id IS NULL"),
            postgresql_where=text("parent_id IS NULL"),
        ),
    )

    id = Column(Integer, primary_key=True)
    slug = Column(String, nullable=False)
    destination_type = Column(Enum(DestinationType, native_enum=False), nullable=False, default=DestinationType.COUNTRY, index=True)
    parent_id = Column(Integer, ForeignKey("destinations.id", ondelete="RESTRICT"), nullable=True, index=True)
    status = Column(Enum(DestinationStatus, native_enum=False), nullable=False, default=DestinationStatus.DRAFT, index=True)
    country_code = Column(String(2), nullable=True)
    hero_image_url = Column(Text, nullable=True)
    hero_prompt = Column(Text, nullable=True)
    avg_price = Column(Float, nullable=True)
    currency = Column(String, nullable=True, default="USD")
    popularity = Column(Integer, nullable=False, default=0, index=True)
    rating = Column(Float, nullable=True)
    reviews_count = Column(Integer, nullable=False, default=0)
    is_featured = Column(Boolean, nullable=False, default=False)
    sort_order = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc),
        nullable=False,
    )

    parent = relationship("Destination", remote_side=[id], back_populates="children")
    children = relationship("Destination", back_populates="parent")
    translations = relationship(
        "DestinationTranslation", back_populates="destination", cascade="all, delete-orphan"
    )
    aliases = relationship(
        "DestinationAlias", back_populates="destination", cascade="all, delete-orphan"
    )


class DestinationTranslation(Base):
    """Per-locale editorial content for a single destination.

    One row per ``(destination_id, locale)``. Free-form list fields
    (``highlights``, ``tips``, ``facts``) follow the package convention and hold
    JSON-encoded text.
    """

    __tablename__ = "destination_translations"
    __table_args__ = (
        Index("uq_destination_translations_destination_locale", "destination_id", "locale", unique=True),
    )

    id = Column(Integer, primary_key=True)
    destination_id = Column(Integer, ForeignKey("destinations.id", ondelete="CASCADE"), nullable=False)
    locale = Column(Enum(DestinationLocale, native_enum=False), nullable=False, index=True)
    name = Column(String, nullable=False)
    tagline = Column(String, nullable=True)
    description = Column(Text, nullable=True)
    best_season_text = Column(Text, nullable=True)
    visa_info = Column(Text, nullable=True)
    weather = Column(Text, nullable=True)
    highlights = Column(Text, nullable=True)
    tips = Column(Text, nullable=True)
    facts = Column(Text, nullable=True)
    meta_title = Column(String, nullable=True)
    meta_description = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    updated_at = Column(
        DateTime,
        default=lambda: datetime.datetime.now(datetime.timezone.utc),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc),
        nullable=False,
    )

    destination = relationship("Destination", back_populates="translations")


class DestinationAlias(Base):
    """Lookup alias for a destination (e.g. "Türkiye" -> "turkey").

    Uniqueness strategy: ``alias`` stores a *normalized* string (lower-cased,
    whitespace-collapsed, diacritics folded at the application level) and is
    globally unique, so a given text form maps to exactly one destination
    regardless of language. ``locale`` is a nullable, informational hint about
    which language the alias belongs to and deliberately does NOT participate in
    the unique key (a NULL locale would defeat a composite unique index on both
    SQLite and PostgreSQL). Aliases are curated, never auto-created from package
    text.
    """

    __tablename__ = "destination_aliases"

    id = Column(Integer, primary_key=True)
    destination_id = Column(Integer, ForeignKey("destinations.id", ondelete="CASCADE"), nullable=False, index=True)
    alias = Column(String, nullable=False, index=True, unique=True)
    locale = Column(Enum(DestinationLocale, native_enum=False), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)

    destination = relationship("Destination", back_populates="aliases")
