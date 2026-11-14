import os, uuid, smtplib, base64, hashlib, secrets, json, shutil
from pathlib import Path
from functools import wraps
from email.message import EmailMessage
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import quote
import requests
from flask import Flask, render_template, request, redirect, url_for, flash, session, send_from_directory, abort, jsonify
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from markupsafe import escape
import re
from datetime import datetime, timedelta, timezone
from sqlalchemy import inspect, UniqueConstraint, or_
from sqlalchemy.exc import SQLAlchemyError

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / '.env')
DATA_ROOT = Path(os.getenv('DATA_ROOT') or str(BASE_DIR / 'instance'))
INSTANCE_DIR = DATA_ROOT
UPLOAD_ROOT = Path(os.getenv('UPLOAD_ROOT') or str(INSTANCE_DIR / 'uploads'))
PRODUCT_UPLOADS = UPLOAD_ROOT / 'products'
ID_UPLOADS = UPLOAD_ROOT / 'ids'
PROFILE_UPLOADS = UPLOAD_ROOT / 'profiles'
MESSAGE_UPLOADS = UPLOAD_ROOT / 'messages'
BANNER_UPLOADS = UPLOAD_ROOT / 'banners'
for folder in (INSTANCE_DIR, PRODUCT_UPLOADS, ID_UPLOADS, PROFILE_UPLOADS, MESSAGE_UPLOADS, BANNER_UPLOADS): folder.mkdir(parents=True, exist_ok=True)

def eat_time(dt):
    """Format stored UTC message timestamps as Kenya/East Africa time."""
    if not dt:
        return ''
    if getattr(dt, 'tzinfo', None) is not None:
        dt = dt.astimezone(timezone(timedelta(hours=3)))
    else:
        dt = dt + timedelta(hours=3)
    return dt.strftime('%I:%M %p').lstrip('0')


app = Flask(__name__)
app.jinja_env.globals['eat_time'] = eat_time
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'change-this-campusloop-secret-before-deployment')
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL', 'sqlite:///' + str(INSTANCE_DIR / 'campusloop.db'))
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 12 * 1024 * 1024
# Student sessions expire after 30 minutes with no CampusLoop activity.
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=30)
app.config['ADMIN_USERNAME'] = os.getenv('ADMIN_USERNAME', 'admin')
app.config['ADMIN_PASSWORD'] = os.getenv('ADMIN_PASSWORD', 'ChangeMe123!')

# Email / M-PESA configuration. Keep secrets in .env and never commit them.
app.config['SMTP_USE_SSL'] = os.getenv('SMTP_USE_SSL', 'false').lower() == 'true'
app.config['BREVO_API_KEY'] = os.getenv('BREVO_API_KEY', '')
app.config['BREVO_SENDER_EMAIL'] = os.getenv('BREVO_SENDER_EMAIL', os.getenv('SMTP_FROM', ''))
app.config['BREVO_SENDER_NAME'] = os.getenv('BREVO_SENDER_NAME', 'CampusLoop')
app.config['MPESA_ENV'] = os.getenv('MPESA_ENV', 'sandbox').lower()
app.config['MPESA_CONSUMER_KEY'] = os.getenv('MPESA_CONSUMER_KEY', '')
app.config['MPESA_CONSUMER_SECRET'] = os.getenv('MPESA_CONSUMER_SECRET', '')
app.config['MPESA_SHORTCODE'] = os.getenv('MPESA_SHORTCODE', '')
app.config['MPESA_PASSKEY'] = os.getenv('MPESA_PASSKEY', '')
app.config['MPESA_CALLBACK_URL'] = os.getenv('MPESA_CALLBACK_URL', '')
app.config['MPESA_ACCOUNT_REFERENCE'] = os.getenv('MPESA_ACCOUNT_REFERENCE', 'CampusLoop')
app.config['MPESA_TRANSACTION_DESC'] = os.getenv('MPESA_TRANSACTION_DESC', 'CampusLoop listing fee')
app.config['MPESA_TRANSACTION_TYPE'] = os.getenv('MPESA_TRANSACTION_TYPE', 'CustomerPayBillOnline')
app.config['MPESA_PARTY_B'] = os.getenv('MPESA_PARTY_B', '')
app.config['MPESA_TIMEOUT'] = int(os.getenv('MPESA_TIMEOUT', '30'))
# Local testing switch: when true, listing fees are marked paid without contacting Daraja.
# Keep false for real/sandbox STK testing and production.
app.config['MPESA_BYPASS_STK'] = os.getenv('MPESA_BYPASS_STK', 'false').lower() == 'true'

@app.route('/manifest.webmanifest')
def pwa_manifest():
    return send_from_directory(BASE_DIR / 'static', 'manifest.json', mimetype='application/manifest+json')

@app.route('/service-worker.js')
def pwa_service_worker():
    return send_from_directory(BASE_DIR / 'static', 'sw.js', mimetype='application/javascript')

db = SQLAlchemy(app)
ALLOWED = {'jpg', 'jpeg', 'png', 'webp'}

DEFAULT_LOCATIONS = ['Kirima', 'G-town', 'Jilad', 'Sunrise', 'Tonnes', 'Runda', 'Kihuri', 'Castel']
DEFAULT_CATEGORY_SPECS = {
    'Books & notes': [
        {'name':'Course / Unit','type':'text','required':True},
        {'name':'Author','type':'text','required':False},
        {'name':'Edition','type':'text','required':False},
    ],
    'Electronics': [
        {'name':'Brand','type':'text','required':True},
        {'name':'Model','type':'text','required':False},
        {'name':'Storage / Capacity','type':'text','required':False},
        {'name':'Warranty','type':'text','required':False},
    ],
    'Clothing & shoes': [
        {'name':'Brand','type':'text','required':False},
        {'name':'Size','type':'text','required':True},
        {'name':'Gender','type':'text','required':False},
        {'name':'Material','type':'text','required':False},
    ],
    'Room essentials': [
        {'name':'Material','type':'text','required':False},
        {'name':'Dimensions','type':'text','required':False},
        {'name':'Colour','type':'text','required':False},
    ],
    'Sports & hobbies': [
        {'name':'Brand','type':'text','required':False},
        {'name':'Type','type':'text','required':True},
        {'name':'Size','type':'text','required':False},
        {'name':'Accessories included','type':'text','required':False},
    ],
    'Other': [
        {'name':'Brand / Make','type':'text','required':False},
        {'name':'Size / Dimensions','type':'text','required':False},
        {'name':'Colour','type':'text','required':False},
    ],
}
DEFAULT_BUYING_TIPS = {
    'Books & notes': ['Check the edition and unit/course before buying.', 'Flip through pages to confirm there are no missing or heavily damaged pages.', 'Do not send money before inspecting the item.'],
    'Electronics': ['Test the device, charger, ports and major functions before paying.', 'Check the serial/IMEI where applicable and confirm accessories included.', 'Meet in a safe public place and do not send money before inspection.'],
    'Clothing & shoes': ['Confirm the size and inspect for stains, tears, worn soles or broken zips.', 'Try on or compare measurements where practical.', 'Do not send money before inspecting the item.'],
    'Room essentials': ['Check dimensions and access routes before arranging collection.', 'Inspect stability, material, scratches and any damage.', 'Agree delivery/installation costs and do not send money before inspection.'],
    'Sports & hobbies': ['Inspect wear, cracks and moving/safety parts before use.', 'Test the item where practical and confirm all included accessories.', 'Do not send money before inspecting the item.'],
    'Other': ['Inspect the item carefully and confirm that the description matches what you receive.', 'Ask about defects, missing parts and any extra costs.', 'Meet safely and do not send money before inspection.'],
}

def parse_spec_schema(raw):
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict) and x.get('name')]
    except Exception:
        pass
    return []

def specs_json(values):
    return json.dumps(values or [], ensure_ascii=False)

def category_specs(category):
    return parse_spec_schema(category.specifications) or DEFAULT_CATEGORY_SPECS.get(category.name, DEFAULT_CATEGORY_SPECS['Other'])

def category_tips(category):
    try:
        tips = json.loads(category.buying_tips or '[]')
        if isinstance(tips, list) and tips:
            return tips
    except Exception:
        pass
    return DEFAULT_BUYING_TIPS.get(category.name, DEFAULT_BUYING_TIPS['Other'])

def parse_specs_form(category):
    values = {}
    for field in category_specs(category):
        key = field['name']
        value = request.form.get('spec_' + re.sub(r'[^a-z0-9]+', '_', key.lower()).strip('_'), '').strip()
        if value:
            values[key] = value
    return values

def spec_input_key(name):
    return re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')

def listing_is_new(listing):
    now = datetime.utcnow()
    if getattr(listing, 'new_until', None):
        return listing.new_until > now
    created = listing.created_at
    return bool(created and created >= (now - timedelta(hours=24)))

def global_inbox_new_count(student_id):
    if not student_id:
        return 0
    seen = InboxSeen.query.filter_by(student_id=student_id).first()
    last_seen_id = seen.last_seen_message_id if seen else 0
    conversation_ids = db.session.query(Conversation.id).filter(
        (Conversation.buyer_id == student_id) | (Conversation.seller_id == student_id)
    ).subquery()
    return Message.query.filter(
        Message.conversation_id.in_(conversation_ids),
        Message.sender_id != student_id,
        Message.id > (last_seen_id or 0),
    ).count()

def mark_global_inbox_seen(student_id):
    if not student_id:
        return
    latest = db.session.query(db.func.max(Message.id)).join(
        Conversation, Message.conversation_id == Conversation.id
    ).filter(
        (Conversation.buyer_id == student_id) | (Conversation.seller_id == student_id)
    ).scalar() or 0
    seen = InboxSeen.query.filter_by(student_id=student_id).first()
    if not seen:
        db.session.add(InboxSeen(student_id=student_id, last_seen_message_id=latest))
    elif latest > (seen.last_seen_message_id or 0):
        seen.last_seen_message_id = latest
    db.session.commit()

@app.context_processor
def inject_market_helpers():
    return {'category_specs': category_specs, 'category_tips': category_tips, 'spec_input_key': spec_input_key, 'listing_is_new': listing_is_new}

@app.context_processor
def inject_student_context():
    """Expose the signed-in student's verification state to public templates."""
    student = db.session.get(Student, session.get('student_id')) if session.get('student_id') else None
    return {
        'nav_student': student,
        'student_can_post': bool(student and student.status == 'approved' and student.email_verified and student.phone_verified),
        'inbox_unread_count': (global_inbox_new_count(session.get('student_id')) if session.get('student_id') else 0),
        'notification_unread_count': (Notification.query.filter_by(student_id=session.get('student_id'), is_read=False).filter(Notification.kind != 'message').count() if session.get('student_id') else 0),
        'site_contact': SiteSetting.query.first() if 'SiteSetting' in globals() else None,
    }

class Student(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    admission_number = db.Column(db.String(80), unique=True, nullable=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(160), unique=True, nullable=True)
    phone = db.Column(db.String(40), nullable=True, default=None)
    password_hash = db.Column(db.String(255), nullable=False)
    id_front = db.Column(db.String(255), nullable=True)
    id_back = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(30), default='approved', nullable=False)
    email_verified = db.Column(db.Boolean, default=False, nullable=False)
    phone_verified = db.Column(db.Boolean, default=False, nullable=False)
    profile_picture = db.Column(db.String(255), nullable=True)

class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    specifications = db.Column(db.Text, nullable=True)
    buying_tips = db.Column(db.Text, nullable=True)

class Location(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)

class Listing(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(160), nullable=False)
    description = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(80), nullable=False)
    price = db.Column(db.Float, nullable=False)
    image_names = db.Column(db.Text, nullable=False)
    seller_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('location.id'), nullable=True)
    location = db.relationship('Location', foreign_keys=[location_id])
    condition = db.Column(db.String(80), nullable=True)
    negotiable = db.Column(db.Boolean, default=False, nullable=False)
    specifications = db.Column(db.Text, nullable=True)
    views = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    new_until = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(30), default='pending')
    seller = db.relationship('Student', backref='listings')

class ListingView(db.Model):
    __tablename__ = 'listing_view'
    id = db.Column(db.Integer, primary_key=True)
    listing_id = db.Column(db.Integer, db.ForeignKey('listing.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    viewed_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    __table_args__ = (UniqueConstraint('listing_id', 'student_id', name='uq_listing_view_account'),)

class StudentInterest(db.Model):
    __tablename__ = 'student_interest'
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False, index=True)
    interest_type = db.Column(db.String(24), nullable=False)  # category, keyword, location
    value = db.Column(db.String(120), nullable=False)
    weight = db.Column(db.Integer, default=1, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint('student_id', 'interest_type', 'value', name='uq_student_interest_value'),)

class StudentMarketplaceState(db.Model):
    __tablename__ = 'student_marketplace_state'
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), primary_key=True)
    last_listing_check_at = db.Column(db.DateTime, nullable=True)

class Payment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    listing_id = db.Column(db.Integer, db.ForeignKey('listing.id'), nullable=False, unique=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    phone = db.Column(db.String(40), nullable=False)
    status = db.Column(db.String(30), default='initiated', nullable=False)
    merchant_request_id = db.Column(db.String(100), nullable=True, index=True)
    checkout_request_id = db.Column(db.String(100), nullable=True, unique=True, index=True)
    mpesa_receipt = db.Column(db.String(100), nullable=True)
    result_code = db.Column(db.String(30), nullable=True)
    result_description = db.Column(db.String(255), nullable=True)
    callback_payload = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now(), nullable=False)
    listing = db.relationship('Listing', backref=db.backref('payment', uselist=False))
    student = db.relationship('Student', backref='payments')

class Bookmark(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    listing_id = db.Column(db.Integer, db.ForeignKey('listing.id'), nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    __table_args__ = (db.UniqueConstraint('student_id', 'listing_id', name='uq_bookmark_student_listing'),)
    student = db.relationship('Student', backref='bookmarks')
    listing = db.relationship('Listing', backref='bookmarks')

class Conversation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    listing_id = db.Column(db.Integer, db.ForeignKey('listing.id'), nullable=False)
    buyer_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    seller_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now(), nullable=False)
    listing = db.relationship('Listing', backref='conversations')
    buyer = db.relationship('Student', foreign_keys=[buyer_id], backref='buyer_conversations')
    seller = db.relationship('Student', foreign_keys=[seller_id], backref='seller_conversations')
    messages = db.relationship('Message', backref='conversation', cascade='all, delete-orphan', order_by='Message.created_at')
    __table_args__ = (db.UniqueConstraint('listing_id', 'buyer_id', name='uq_conversation_listing_buyer'),)

class StudentBlock(db.Model):
    __tablename__ = 'student_block'
    id = db.Column(db.Integer, primary_key=True)
    blocker_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    blocked_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    __table_args__ = (db.UniqueConstraint('blocker_id', 'blocked_id', name='uq_student_block_pair'),)

class ConversationUserState(db.Model):
    __tablename__ = 'conversation_user_state'
    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey('conversation.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    hidden = db.Column(db.Boolean, default=False, nullable=False)
    cleared_through_message_id = db.Column(db.Integer, nullable=True, default=0)
    __table_args__ = (db.UniqueConstraint('conversation_id', 'student_id', name='uq_conversation_user_state'),)

class ConversationRead(db.Model):
    __tablename__ = 'conversation_read'
    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey('conversation.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    last_read_message_id = db.Column(db.Integer, nullable=True)
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now(), nullable=False)
    __table_args__ = (db.UniqueConstraint('conversation_id', 'student_id', name='uq_conversation_read_account'),)

class InboxSeen(db.Model):
    __tablename__ = 'inbox_seen'
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False, unique=True)
    last_seen_message_id = db.Column(db.Integer, nullable=True, default=0)
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now(), nullable=False)

class Message(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey('conversation.id'), nullable=False)
    sender_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False)
    body = db.Column(db.Text, nullable=False, default='')
    image_name = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    sender = db.relationship('Student', backref='messages')

class SiteSetting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    support_phone = db.Column(db.String(80), nullable=True)
    support_email = db.Column(db.String(160), nullable=True)
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now(), nullable=False)

class Banner(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    headline = db.Column(db.String(120), nullable=False)
    description = db.Column(db.String(240), nullable=True)
    category = db.Column(db.String(80), nullable=False)
    image_name = db.Column(db.String(255), nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)

class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('student.id'), nullable=False, index=True)
    title = db.Column(db.String(160), nullable=False)
    body = db.Column(db.Text, nullable=False)
    kind = db.Column(db.String(40), default='general', nullable=False)
    link = db.Column(db.String(255), nullable=True)
    is_read = db.Column(db.Boolean, default=False, nullable=False)
    popup_shown = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    student = db.relationship('Student', backref='notifications')

@app.template_global()
def is_blocked_between(student_a_id, student_b_id):
    if not student_a_id or not student_b_id or student_a_id == student_b_id:
        return False
    return db.session.query(StudentBlock.id).filter(
        or_(
            (StudentBlock.blocker_id == student_a_id) & (StudentBlock.blocked_id == student_b_id),
            (StudentBlock.blocker_id == student_b_id) & (StudentBlock.blocked_id == student_a_id),
        )
    ).first() is not None

def conversations_are_blocked(conversation):
    return is_blocked_between(conversation.buyer_id, conversation.seller_id)

def block_state_for(conversation, student_id):
    other_id = conversation.seller_id if conversation.buyer_id == student_id else conversation.buyer_id
    mine = StudentBlock.query.filter_by(blocker_id=student_id, blocked_id=other_id).first()
    theirs = StudentBlock.query.filter_by(blocker_id=other_id, blocked_id=student_id).first()
    return bool(mine), bool(theirs), other_id

def conversation_user_state(conversation_id, student_id, create=False):
    state = ConversationUserState.query.filter_by(conversation_id=conversation_id, student_id=student_id).first()
    if not state and create:
        state = ConversationUserState(conversation_id=conversation_id, student_id=student_id, hidden=False, cleared_through_message_id=0)
        db.session.add(state)
    return state

def visible_messages_for(conversation, student_id):
    state = conversation_user_state(conversation.id, student_id)
    cleared = state.cleared_through_message_id if state else 0
    return [m for m in conversation.messages if m.id > (cleared or 0)]

def remove_message_files(messages):
    for message in messages:
        if message.image_name:
            try: (MESSAGE_UPLOADS / message.image_name).unlink(missing_ok=True)
            except Exception: pass

typing_state = {}

def allowed_image(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED

def save_upload(file, destination):
    if not file or not file.filename: return None
    if not allowed_image(file.filename): raise ValueError('Please upload a JPG, JPEG, PNG, or WEBP image.')
    ext = file.filename.rsplit('.', 1)[1].lower()
    name = secure_filename(uuid.uuid4().hex + '.' + ext)
    file.save(destination / name)
    return name

def save_message_image(file):
    return save_upload(file, MESSAGE_UPLOADS)

def send_email(to, subject, body, html_body=None, attachments=None):
    """Send transactional email through Brevo's HTTP API. Supports optional attachments."""
    if not to:
        return False
    api_key = app.config['BREVO_API_KEY']
    sender_email = app.config['BREVO_SENDER_EMAIL']
    sender_name = app.config['BREVO_SENDER_NAME']
    if not api_key or not sender_email:
        app.logger.warning('Brevo is not configured; email to %s was not sent.', to)
        return False
    html = html_body or '<html><body><pre style="font-family:Arial,sans-serif;white-space:pre-wrap">' + body.replace('&','&amp;').replace('<','&lt;').replace('>','&gt;') + '</pre></body></html>'
    payload = {
        'sender': {'name': sender_name, 'email': sender_email},
        'to': [{'email': to}],
        'subject': subject,
        'textContent': body,
        'htmlContent': html,
    }
    if attachments:
        payload['attachment'] = []
        for item in attachments:
            entry = {'name': item['name'], 'content': item['content']}
            payload['attachment'].append(entry)
    try:
        response = requests.post(
            'https://api.brevo.com/v3/smtp/email',
            headers={'api-key': api_key, 'Content-Type': 'application/json', 'Accept': 'application/json'},
            json=payload,
            timeout=20,
        )
        response.raise_for_status()
        app.logger.info('Brevo email sent to %s: %s', to, response.json().get('messageId', 'accepted'))
        return True
    except Exception as exc:
        app.logger.exception('Could not send Brevo email to %s: %s', to, exc)
        return False


def send_notice(student, event, details='', security=False):
    """Send event-relevant email notifications."""
    if not student or not student.email:
        return False
    if security:
        subject = f'CampusLoop security notice: {event}'
        body = f"Hello {student.full_name},\n\nThis is an account-security notice from CampusLoop.\n{details}\n\nIf you do not recognize this activity, contact the CampusLoop administrators.\n\nCampusLoop Security"
    else:
        subject = f'CampusLoop update: {event}'
        body = f"Hello {student.full_name},\n\nThere is an update about your CampusLoop account or listing.\n{details}\n\nCampusLoop Team"
    try:
        db.session.add(Notification(student_id=student.id, title=event, body=details[:500] or subject, kind='security' if security else 'general'))
        db.session.commit()
    except Exception:
        db.session.rollback()
    return send_email(student.email, subject, body)

def normalize_mpesa_phone(value):
    digits = re.sub(r'\D', '', value or '')
    if digits.startswith('254') and len(digits) == 12:
        return digits
    if digits.startswith('0') and len(digits) == 10:
        return '254' + digits[1:]
    if len(digits) == 9 and digits.startswith('7'):
        return '254' + digits
    raise ValueError('Enter a valid Kenyan M-PESA number, for example 0712345678.')

def listing_fee(price):
    # STK Push Amount is an integer. Round the exact 2% fee to the nearest KSh.
    fee = (Decimal(str(price)) * Decimal('0.02')).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    return max(1, int(fee))

def mpesa_base_url():
    return 'https://api.safaricom.co.ke' if app.config['MPESA_ENV'] == 'production' else 'https://sandbox.safaricom.co.ke'

def mpesa_configured():
    required = [
        app.config['MPESA_CONSUMER_KEY'],
        app.config['MPESA_CONSUMER_SECRET'],
        app.config['MPESA_SHORTCODE'],
        app.config['MPESA_PASSKEY'],
        app.config['MPESA_CALLBACK_URL'],
    ]
    return all(required)

def mpesa_access_token():
    if not mpesa_configured():
        raise RuntimeError('M-PESA is not configured. Add the Daraja credentials and public callback URL to .env.')
    auth = base64.b64encode(
        f"{app.config['MPESA_CONSUMER_KEY']}:{app.config['MPESA_CONSUMER_SECRET']}".encode()
    ).decode()
    url = mpesa_base_url() + '/oauth/v1/generate?grant_type=client_credentials'
    response = requests.get(
        url,
        headers={'Authorization': f'Basic {auth}'},
        timeout=app.config['MPESA_TIMEOUT'],
    )
    response.raise_for_status()
    data = response.json()
    token = data.get('access_token')
    if not token:
        raise RuntimeError('Daraja did not return an access token.')
    return token

def initiate_stk_push(payment):
    phone = normalize_mpesa_phone(payment.phone)
    timestamp = __import__('datetime').datetime.now().strftime('%Y%m%d%H%M%S')
    password_raw = f"{app.config['MPESA_SHORTCODE']}{app.config['MPESA_PASSKEY']}{timestamp}"
    password = base64.b64encode(password_raw.encode()).decode()
    payload = {
        'BusinessShortCode': app.config['MPESA_SHORTCODE'],
        'Password': password,
        'Timestamp': timestamp,
        'TransactionType': app.config['MPESA_TRANSACTION_TYPE'],
        'Amount': payment.amount,
        'PartyA': phone,
        'PartyB': app.config['MPESA_PARTY_B'] or app.config['MPESA_SHORTCODE'],
        'PhoneNumber': phone,
        'CallBackURL': app.config['MPESA_CALLBACK_URL'],
        'AccountReference': f"{app.config['MPESA_ACCOUNT_REFERENCE']}-{payment.listing_id}",
        'TransactionDesc': app.config['MPESA_TRANSACTION_DESC'],
    }
    token = mpesa_access_token()
    response = requests.post(
        mpesa_base_url() + '/mpesa/stkpush/v1/processrequest',
        headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
        json=payload,
        timeout=app.config['MPESA_TIMEOUT'],
    )
    response.raise_for_status()
    data = response.json()
    if str(data.get('ResponseCode')) != '0':
        raise RuntimeError(data.get('ResponseDescription') or data.get('errorMessage') or 'M-PESA rejected the STK Push request.')
    payment.merchant_request_id = data.get('MerchantRequestID')
    payment.checkout_request_id = data.get('CheckoutRequestID')
    payment.status = 'stk_sent'
    payment.result_description = data.get('CustomerMessage') or data.get('ResponseDescription')
    db.session.commit()
    return data

@app.before_request
def enforce_student_inactivity_timeout():
    """Expire student sessions after 30 minutes without a CampusLoop request.

    Activity on other Chrome tabs/sites does not keep the CampusLoop session alive;
    only requests to CampusLoop refresh the inactivity timer.
    """
    sid = session.get('student_id')
    if not sid:
        return

    now = datetime.utcnow()
    last_activity_raw = session.get('last_activity')
    if last_activity_raw:
        try:
            last_activity = datetime.fromisoformat(last_activity_raw)
        except (TypeError, ValueError):
            last_activity = now
        if now - last_activity >= timedelta(minutes=30):
            session.clear()
            flash('Your session expired after 30 minutes of inactivity. Please sign in again.', 'warning')
            return redirect(url_for('home'))

    session.permanent = True
    session['last_activity'] = now.isoformat()

def generate_email_verification_token(student):
    serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])
    return serializer.dumps({'student_id': student.id, 'email': student.email}, salt='campusloop-email-verification')


def student_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        sid = session.get('student_id')
        if not sid:
            flash('Please sign in to continue.', 'warning'); return redirect(url_for('login'))
        student = db.session.get(Student, sid)
        if not student:
            # An administrator may have permanently deleted this account in another session.
            # Reject the stale signed-in cookie on the very next request.
            session.clear()
            flash('This CampusLoop account has been deleted and is no longer available. Please contact support if you believe this is an error.', 'danger')
            return redirect(url_for('login'))
        if student.status == 'suspended':
            session.pop('student_id', None)
            flash('This account is suspended. Contact CampusLoop support if you believe this is a mistake.', 'danger')
            return redirect(url_for('login'))
        return fn(*args, **kwargs)
    return wrapper

def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get('is_admin'): return redirect(url_for('admin_login'))
        return fn(*args, **kwargs)
    return wrapper

@app.route('/.well-known/assetlinks.json')
def assetlinks():
    return '''
[
  {
    "relation": [
      "delegate_permission/common.handle_all_urls"
    ],
    "target": {
      "namespace": "android_app",
      "package_name": "com.campusloop.app",
      "sha256_cert_fingerprints": [
        "32:BB:D8:7F:EF:BE:4A:E2:48:8C:90:5C:9A:11:D8:49:94:B7:4D:1C:9D:DD:0D:A6:77:B8:17:42:16:2A:21:47"
      ]
    }
  }
]
''', 200, {'Content-Type': 'application/json'}

def remember_interest(student_id, interest_type, value, amount=1):
    value = (value or '').strip()[:120]
    if not student_id or not value:
        return
    row = StudentInterest.query.filter_by(student_id=student_id, interest_type=interest_type, value=value).first()
    if row:
        row.weight = min((row.weight or 1) + amount, 100)
        row.updated_at = datetime.utcnow()
    else:
        db.session.add(StudentInterest(student_id=student_id, interest_type=interest_type, value=value, weight=max(1, amount)))

def student_interest_rows(student_id):
    if not student_id:
        return []
    return StudentInterest.query.filter_by(student_id=student_id).order_by(StudentInterest.weight.desc(), StudentInterest.updated_at.desc()).limit(30).all()

def listing_matches_interests(listing, interests):
    title = (listing.title or '').lower()
    description = (listing.description or '').lower()
    category = (listing.category or '').lower()
    for interest in interests:
        value = (interest.value or '').lower()
        if interest.interest_type == 'category' and value == category:
            return True
        if interest.interest_type == 'keyword' and value and (value in title or value in description or value in category):
            return True
    return False

def create_matching_listing_notifications(student_id):
    """Create one persistent notification per student/listing match; never touch message notifications."""
    interests = student_interest_rows(student_id)
    state = db.session.get(StudentMarketplaceState, student_id)
    now = datetime.utcnow()
    since = state.last_listing_check_at if state and state.last_listing_check_at else now - timedelta(days=7)
    fresh = Listing.query.filter(Listing.status == 'approved', Listing.seller_id != student_id, or_(Listing.created_at > since, Listing.new_until > since)).order_by(Listing.created_at.desc()).limit(80).all()
    for item in fresh:
        if not interests or not listing_matches_interests(item, interests):
            continue
        link = url_for('listing_detail', listing_id=item.id)
        exists = Notification.query.filter_by(student_id=student_id, kind='listing_match', link=link).first()
        if not exists:
            db.session.add(Notification(student_id=student_id, title=f'New {item.category} listing: {item.title}', body='A newly posted item matches something you have viewed or searched for.', kind='listing_match', link=link, is_read=False, popup_shown=False))
    if not state:
        state = StudentMarketplaceState(student_id=student_id, last_listing_check_at=now)
        db.session.add(state)
    else:
        state.last_listing_check_at = now

def rank_popular_for_student(items, student_id):
    interests = student_interest_rows(student_id) if student_id else []
    categories = {x.value.lower(): x.weight for x in interests if x.interest_type == 'category'}
    keywords = [(x.value.lower(), x.weight) for x in interests if x.interest_type == 'keyword']
    locations = {x.value.lower(): x.weight for x in interests if x.interest_type == 'location'}
    def score(item):
        title = (item.title or '').lower(); desc = (item.description or '').lower(); cat = (item.category or '').lower()
        relevance = categories.get(cat, 0) * 4
        relevance += sum(weight * 2 for word, weight in keywords if word and (word in title or word in desc or word in cat))
        loc = (item.location.name if item.location else '').lower()
        relevance += locations.get(loc, 0) * 3
        # Views are the strongest cold-start signal; a small recency component rotates new popular items upward.
        age_hours = max(0, (datetime.utcnow() - (item.created_at or datetime.utcnow())).total_seconds() / 3600)
        freshness = max(0, 24 - age_hours) / 24
        return ((item.views or 0) * 10 + relevance + freshness, item.views or 0, item.id)
    return sorted(items, key=score, reverse=True)

@app.route('/popular')
@student_required
def popular_listings_page():
    sid = session['student_id']
    items = Listing.query.filter(Listing.status == 'approved', Listing.seller_id != sid).all()
    ranked = rank_popular_for_student(items, sid)
    return render_template('popular.html', listings=ranked, title='Most viewed items')

@app.route('/popular/feed')
@student_required
def popular_feed():
    sid = session['student_id']
    items = rank_popular_for_student(Listing.query.filter(Listing.status == 'approved', Listing.seller_id != sid).all(), sid)[:6]
    return jsonify(items=[{
        'id': item.id, 'title': item.title, 'category': item.category,
        'price': item.price, 'views': item.views or 0,
        'url': url_for('listing_detail', listing_id=item.id),
        'image': url_for('product_image', filename=(item.image_names or '').split('|')[0])
    } for item in items])

@app.route('/')
def home():
    if not session.get('student_id'):
        return render_template('welcome.html')
    current_student_id = session.get('student_id')
    listings_query = Listing.query.filter(Listing.status == 'approved', Listing.seller_id != current_student_id)
    all_listings = listings_query.order_by(Listing.id.desc()).all()

    # Record search/category intent so later fresh listings can be matched to the student.
    selected = request.args.get('category', '').strip()
    q = request.args.get('q', '').strip()
    if selected:
        remember_interest(current_student_id, 'category', selected, 2)
    if q:
        for word in re.findall(r'[A-Za-z0-9]{3,}', q.lower())[:6]:
            remember_interest(current_student_id, 'keyword', word, 2)
    create_matching_listing_notifications(current_student_id)

    # Remember locations of listings the student opens; these become a proximity signal.
    interests = student_interest_rows(current_student_id)
    carousel_listings = []
    seen_categories = set()
    for item in all_listings:
        key = (item.category or 'Other').strip().lower()
        if key not in seen_categories:
            carousel_listings.append(item); seen_categories.add(key)
        if len(carousel_listings) >= 5: break
    if len(carousel_listings) < 5:
        used_ids = {item.id for item in carousel_listings}
        for item in all_listings:
            if item.id not in used_ids: carousel_listings.append(item)
            if len(carousel_listings) >= 5: break

    popular_listings = rank_popular_for_student(all_listings, current_student_id)[:6]
    listings = list(all_listings)
    try: min_price = float(request.args.get('min_price', '') or 0)
    except ValueError: min_price = 0
    try: max_price = float(request.args.get('max_price', '') or 0)
    except ValueError: max_price = 0
    if q:
        ql = q.lower(); listings = [item for item in listings if ql in item.title.lower() or ql in item.description.lower() or ql in item.category.lower() or ql in item.seller.username.lower()]
    if selected: listings = [item for item in listings if item.category == selected]
    if min_price: listings = [item for item in listings if item.price >= min_price]
    if max_price: listings = [item for item in listings if item.price <= max_price]
    recent_listings = [item for item in listings if listing_is_new(item)][:6]
    bookmarked_ids = {b.listing_id for b in Bookmark.query.filter_by(student_id=current_student_id).all()}

    # One-time corner toast: mark only listing-match notifications as displayed; keep them in Notifications.
    popup_notifications = Notification.query.filter_by(student_id=current_student_id, kind='listing_match', popup_shown=False).order_by(Notification.id.desc()).limit(3).all()
    for note in popup_notifications: note.popup_shown = True
    db.session.commit()
    return render_template('home.html', listings=listings, recent_listings=recent_listings, popular_listings=popular_listings, carousel_listings=carousel_listings, banners=Banner.query.filter_by(active=True).order_by(Banner.sort_order, Banner.id).all(), categories=Category.query.filter_by(active=True).order_by(Category.name).all(), selected_category=selected, bookmarked_ids=bookmarked_ids, q=q, min_price=request.args.get('min_price',''), max_price=request.args.get('max_price',''), popup_notifications=popup_notifications)

def normalize_id(value):
    return re.sub(r'[^A-Z0-9]', '', (value or '').upper())

def scan_id_images(back_path, front_path):
    """Try barcode and OCR extraction when optional native tools are installed.
    Manual confirmation is retained as a fallback so registration still works on machines
    without a barcode/OCR engine.
    """
    barcode_value, ocr_text = '', ''
    try:
        from PIL import Image
        from pyzbar.pyzbar import decode
        decoded = decode(Image.open(back_path))
        if decoded:
            barcode_value = decoded[0].data.decode('utf-8', errors='ignore').strip()
    except Exception as exc:
        app.logger.info('Barcode scanner unavailable or no barcode found: %s', exc)
    try:
        import pytesseract
        from PIL import Image
        ocr_text = pytesseract.image_to_string(Image.open(front_path))
    except Exception as exc:
        app.logger.info('OCR unavailable for ID front: %s', exc)
    # The known Karatina-style registration format includes letters, digits and separators.
    match = re.search(r'\b[A-Z]{1,4}\s*\d{1,5}\s*/\s*[A-Z0-9]{2,10}\s*/\s*\d{2,4}\b', ocr_text, re.I)
    extracted_admission = re.sub(r'\s+', '', match.group(0)) if match else ''
    name = ''
    if ocr_text:
        for line in ocr_text.splitlines():
            cleaned = re.sub(r'^(name|student name)\s*:?\s*', '', line.strip(), flags=re.I)
            if cleaned and re.search(r'[A-Za-z]{2,}', cleaned) and not re.search(r'university|expiry|registration|reg no|student identification|karatina', cleaned, re.I):
                name = cleaned[:120]; break
    return barcode_value, extracted_admission, name, ocr_text

@app.route('/register', methods=['GET', 'POST'])
def register():
    """Create a student account and immediately send a CampusLoop welcome email."""
    if request.method == 'POST':
        full_name = request.form.get('full_name', '').strip()
        username = request.form.get('username', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        if not full_name or not username or not email or not password or not confirm_password:
            flash('Complete all fields to create your account.', 'danger')
            return render_template('register.html', full_name=full_name, username=username, email=email)
        if '@' not in email or '.' not in email.rsplit('@', 1)[-1]:
            flash('Enter a valid email address.', 'danger')
            return render_template('register.html', full_name=full_name, username=username, email=email)
        if len(password) < 8:
            flash('Use a password with at least 8 characters.', 'danger')
            return render_template('register.html', full_name=full_name, username=username, email=email)
        if password != confirm_password:
            flash('The passwords do not match.', 'danger')
            return render_template('register.html', full_name=full_name, username=username, email=email)
        if Student.query.filter_by(username=username).first():
            flash('That username is already taken. Choose another one.', 'danger')
            return render_template('register.html', full_name=full_name, username=username, email=email)
        if Student.query.filter_by(email=email).first():
            flash('That email is already linked to an account. Use another email or reset the password.', 'danger')
            return render_template('register.html', full_name=full_name, username=username, email=email)
        student = Student(full_name=full_name, admission_number=None, username=username,
                          email=email, phone=None, password_hash=generate_password_hash(password),
                          id_front=None, id_back=None, status='approved', email_verified=False)
        db.session.add(student)
        db.session.commit()
        verify_link = url_for('verify_email', token=generate_email_verification_token(student), _external=True)
        html = f'''<div style="font-family:Arial,sans-serif;max-width:640px;margin:auto;color:#17342b">
          <div style="background:#123d31;color:#fff;padding:26px;border-radius:18px 18px 0 0"><div style="font-size:26px;font-weight:800">CampusLoop</div><div style="opacity:.82;margin-top:5px">Your campus marketplace</div></div>
          <div style="padding:30px;border:1px solid #dce9e2;border-top:0;border-radius:0 0 18px 18px">
          <h1 style="margin-top:0">Welcome to CampusLoop, {full_name}!</h1>
          <p>Your CampusLoop account has been created successfully. Verify your email to activate sign-in.</p>
          <p>Please verify your email address so your account can receive marketplace and account-recovery emails.</p>
          <p><a href="{verify_link}" style="display:inline-block;background:#14856c;color:#fff;text-decoration:none;padding:13px 20px;border-radius:10px;font-weight:700">Verify my email</a></p>
          <p style="color:#66776f;font-size:13px">This verification link expires in 30 minutes. If you did not create this account, you can ignore this email.</p>
          <p>â€” CampusLoop Team</p></div></div>'''
        sent = send_email(student.email, 'Welcome to CampusLoop â€” verify your email',
                          f'Welcome to CampusLoop, {full_name}! Your account was created successfully and is ready for verification. Verify your email here: {verify_link}', html)
        if sent:
            flash('Welcome to CampusLoop! Check your email and verify your address before signing in.', 'success')
        else:
            flash('Your CampusLoop account was created successfully, but the welcome email could not be sent. Configure Brevo and try again from your profile.', 'warning')
        return redirect(url_for('login'))
    return render_template('register.html', full_name='', username='', email='')

@app.route('/register/account', methods=['GET', 'POST'])
def register_account():
    # Redirect old bookmarks from the removed ID-scanning registration flow.
    return redirect(url_for('register'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        key = request.form.get('username', '').strip(); student = Student.query.filter((Student.username == key) | (Student.email == key.lower())).first()
        if student and check_password_hash(student.password_hash, request.form.get('password', '')):
            if student.status == 'suspended':
                flash('This account is suspended. Contact CampusLoop support if you believe this is a mistake.', 'danger'); return render_template('login.html')
            if not student.email_verified:
                flash('Your account is not verified yet. Please click the verification link in your CampusLoop email, then sign in again.', 'warning'); return render_template('login.html')
            session.clear(); session.permanent = True; session['student_id'] = student.id; session['last_activity'] = datetime.utcnow().isoformat()
            return redirect(url_for('home'))
        flash('Invalid username/email or password.', 'danger')
    return render_template('login.html')

@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        identifier = request.form.get('identifier', '').strip()
        student = Student.query.filter((Student.username == identifier) | (Student.email == identifier.lower())).first()
        if student and student.email and student.email_verified:
            serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])
            token = serializer.dumps({'student_id': student.id}, salt='campusloop-password-reset')
            reset_link = url_for('reset_password', token=token, _external=True)
            html = f'''<div style="font-family:Arial,sans-serif;max-width:620px;margin:auto;color:#17342b"><h2>Reset your CampusLoop password</h2><p>Hello {student.full_name},</p><p>We received a request to reset your password.</p><p><a href="{reset_link}" style="display:inline-block;background:#14856c;color:#fff;text-decoration:none;padding:13px 20px;border-radius:10px;font-weight:700">Reset password</a></p><p>This link expires in 30 minutes and can only be used for your account.</p><p>If you did not request this, ignore this email.</p><p>â€” CampusLoop Security</p></div>'''
            sent = send_email(student.email, 'Reset your CampusLoop password',
                              f'''Hello {student.full_name},\n\nReset your CampusLoop password here. The link expires in 30 minutes:\n\n{reset_link}\n\nIf you did not request this, ignore this email.''', html)
            if not sent:
                app.logger.warning('Password reset email could not be delivered to %s', student.email)
        flash('If the account has a verified email address, password-reset instructions have been sent.', 'success')
        return redirect(url_for('forgot_password'))
    return render_template('forgot_password.html')

@app.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])
    try:
        data = serializer.loads(token, salt='campusloop-password-reset', max_age=1800)
        student = db.session.get(Student, int(data['student_id']))
    except (BadSignature, SignatureExpired, KeyError, ValueError, TypeError):
        student = None
    if not student or not student.email_verified:
        flash('That reset link is invalid or expired. Request a new one.', 'danger')
        return redirect(url_for('forgot_password'))
    if request.method == 'POST':
        password = request.form.get('password', '')
        if len(password) < 8:
            flash('Use a password with at least 8 characters.', 'danger')
        elif password != request.form.get('confirm_password', ''):
            flash('The passwords do not match.', 'danger')
        else:
            student.password_hash = generate_password_hash(password); db.session.commit()
            send_notice(student, 'Password changed', 'Your CampusLoop password was changed. If you did not make this change, contact support.', security=True)
            flash('Password updated. You can now sign in.', 'success')
            return redirect(url_for('login'))
    return render_template('reset_password.html')

@app.route('/logout')
def logout():
    session.clear(); flash('You have been signed out.', 'success'); return redirect(url_for('home'))

@app.route('/profile', methods=['GET', 'POST'])
@student_required
def profile():
    student = db.session.get(Student, session['student_id'])
    if request.method == 'POST':
        action = request.form.get('action')
        if action in {'email', 'phone'}:
            value = request.form.get(action, '').strip()
            if not value:
                flash(f'Enter your {action} address/number first.', 'danger')
            elif action == 'email' and ('@' not in value or '.' not in value.rsplit('@', 1)[-1]):
                flash('Enter a valid email address.', 'danger')
            elif action == 'email' and Student.query.filter(Student.email == value.lower(), Student.id != student.id).first():
                flash('That email is already linked to another account.', 'danger')
            else:
                if action == 'email':
                    new_email = value.lower(); changed = student.email != new_email; student.email = new_email
                    if changed: student.email_verified = False
                    db.session.commit()
                    token = generate_email_verification_token(student); verify_link = url_for('verify_email', token=token, _external=True)
                    sent = send_email(student.email, 'Verify your CampusLoop email address', f'Hello {student.full_name},\n\nClick the link below to verify your CampusLoop email address. The link expires in 30 minutes:\n\n{verify_link}\n\nCampusLoop Team')
                    flash('Verification email sent. Check your inbox and click the verification link.' if sent else 'Email saved, but the verification email could not be sent. Check your Brevo settings.', 'success' if sent else 'danger')
                else:
                    student.phone = value
                    student.phone_verified = request.form.get('demo_verify') == 'yes'
                    db.session.commit()
                    if student.phone_verified:
                        flash('Phone number verified successfully. You can now continue posting your item.', 'success')
                        if request.form.get('next') == 'sell':
                            return redirect(url_for('sell'))
                    else:
                        flash('Phone number saved.', 'success')
        elif action == 'profile_picture':
            try:
                name = save_upload(request.files.get('profile_picture'), PROFILE_UPLOADS)
                if not name: raise ValueError('Choose a profile picture first.')
                old = student.profile_picture; student.profile_picture = name; db.session.commit()
                if old:
                    try: (PROFILE_UPLOADS / old).unlink(missing_ok=True)
                    except Exception: pass
                flash('Profile picture updated.', 'success')
            except ValueError as exc: flash(str(exc), 'danger')
        elif action == 'remove_profile_picture':
            old=student.profile_picture; student.profile_picture=None; db.session.commit()
            if old:
                try: (PROFILE_UPLOADS / old).unlink(missing_ok=True)
                except Exception: pass
            flash('Profile picture removed.', 'success')
        return redirect(url_for('profile'))
    return render_template('profile.html', student=student)

@app.route('/change-password', methods=['GET', 'POST'])
@student_required
def change_password():
    student=db.session.get(Student, session['student_id'])
    if request.method == 'POST':
        current=request.form.get('current_password',''); new=request.form.get('password',''); confirm=request.form.get('confirm_password','')
        if not check_password_hash(student.password_hash, current): flash('Your current password is incorrect.', 'danger')
        elif len(new) < 8: flash('Use a new password with at least 8 characters.', 'danger')
        elif new != confirm: flash('The new passwords do not match.', 'danger')
        else:
            student.password_hash=generate_password_hash(new); db.session.commit(); send_notice(student,'Password changed','Your CampusLoop password was changed. If you did not make this change, contact support.',security=True); flash('Password changed successfully.', 'success'); return redirect(url_for('profile'))
    return render_template('change_password.html')

@app.route('/delete-account', methods=['POST'])
@student_required
def delete_account():
    student = db.session.get(Student, session['student_id'])
    if not student:
        session.clear()
        return redirect(url_for('home'))

    student_id = student.id
    listings = Listing.query.filter_by(seller_id=student_id).all()
    conversations = Conversation.query.filter(
        (Conversation.buyer_id == student_id) | (Conversation.seller_id == student_id)
    ).all()

    try:
        # Remove conversation children first. These rows have foreign keys to
        # both the conversation and the student and can otherwise make the
        # production PostgreSQL delete fail with a 500 error.
        conversation_ids = [c.id for c in conversations]
        if conversation_ids:
            messages = Message.query.filter(Message.conversation_id.in_(conversation_ids)).all()
            for message in messages:
                if message.image_name:
                    try:
                        (MESSAGE_UPLOADS / message.image_name).unlink(missing_ok=True)
                    except Exception:
                        pass
            ConversationRead.query.filter(ConversationRead.conversation_id.in_(conversation_ids)).delete(synchronize_session=False)
            ConversationUserState.query.filter(ConversationUserState.conversation_id.in_(conversation_ids)).delete(synchronize_session=False)
            Message.query.filter(Message.conversation_id.in_(conversation_ids)).delete(synchronize_session=False)
            Conversation.query.filter(Conversation.id.in_(conversation_ids)).delete(synchronize_session=False)

        # Remove account-level relationships in both directions.
        StudentBlock.query.filter(
            (StudentBlock.blocker_id == student_id) | (StudentBlock.blocked_id == student_id)
        ).delete(synchronize_session=False)
        ConversationRead.query.filter_by(student_id=student_id).delete(synchronize_session=False)
        ConversationUserState.query.filter_by(student_id=student_id).delete(synchronize_session=False)
        InboxSeen.query.filter_by(student_id=student_id).delete(synchronize_session=False)
        StudentInterest.query.filter_by(student_id=student_id).delete(synchronize_session=False)
        StudentMarketplaceState.query.filter_by(student_id=student_id).delete(synchronize_session=False)
        ListingView.query.filter_by(student_id=student_id).delete(synchronize_session=False)
        Bookmark.query.filter_by(student_id=student_id).delete(synchronize_session=False)
        Notification.query.filter_by(student_id=student_id).delete(synchronize_session=False)
        Payment.query.filter_by(student_id=student_id).delete(synchronize_session=False)

        # Remove listings owned by this student and every listing child row.
        for listing in listings:
            listing_id = listing.id
            ListingView.query.filter_by(listing_id=listing_id).delete(synchronize_session=False)
            Payment.query.filter_by(listing_id=listing_id).delete(synchronize_session=False)
            Bookmark.query.filter_by(listing_id=listing_id).delete(synchronize_session=False)
            for filename in (listing.image_names or '').split('|'):
                if filename:
                    try:
                        (PRODUCT_UPLOADS / filename).unlink(missing_ok=True)
                    except Exception:
                        pass
            db.session.delete(listing)

        # Remove the student's private uploaded files as part of account deletion.
        for folder, filename in ((PROFILE_UPLOADS, student.profile_picture),
                                 (ID_UPLOADS, student.id_front),
                                 (ID_UPLOADS, student.id_back)):
            if filename:
                try:
                    (folder / filename).unlink(missing_ok=True)
                except Exception:
                    pass

        db.session.delete(student)
        db.session.commit()
        session.clear()
        flash('Your CampusLoop account and its associated history have been permanently deleted.', 'success')
        return redirect(url_for('home'))
    except SQLAlchemyError:
        db.session.rollback()
        flash('We could not delete your account right now. Nothing was deleted. Please try again.', 'danger')
        return redirect(url_for('profile'))

@app.route('/report-problem', methods=['GET','POST'])
def report_problem():
    student=db.session.get(Student, session['student_id']) if session.get('student_id') else None
    if request.method=='POST':
        subject=request.form.get('subject','').strip(); details=request.form.get('details','').strip(); contact=(student.email if student else request.form.get('email','').strip())
        if not subject or not details or not contact: flash('Please add a subject, your contact email, and describe the problem.', 'danger')
        else:
            recipient=app.config.get('BREVO_SENDER_EMAIL')
            sender_name=student.full_name if student else request.form.get('name','Guest')
            sent=send_email(recipient, f'CampusLoop problem report: {subject}', f'From: {sender_name}\nEmail: {contact}\n\n{details}') if recipient else False
            flash('Problem report sent to CampusLoop support.' if sent else 'Your report could not be sent right now. Please try again later.', 'success' if sent else 'danger')
            if sent: return redirect(url_for('profile') if student else url_for('home'))
    return render_template('report_problem.html', student=student)

@app.route('/verify-email/<token>')
def verify_email(token):
    serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])
    try:
        data = serializer.loads(token, salt='campusloop-email-verification', max_age=1800)
        student = db.session.get(Student, int(data['student_id']))
        if not student or not student.email or student.email.lower() != str(data['email']).lower():
            raise ValueError('email mismatch')
    except (BadSignature, SignatureExpired, KeyError, ValueError, TypeError):
        flash('That email verification link is invalid or expired. Request a new one from My Profile.', 'danger')
        return redirect(url_for('profile') if session.get('student_id') else url_for('login'))
    student.email_verified = True
    db.session.commit()
    return render_template('verify_success.html', student=student)

@app.route('/verify', methods=['GET', 'POST'])
@student_required
def verify_contact():
    # Compatibility route for older bookmarks: verification is now managed from the profile.
    return redirect(url_for('profile'))

@app.route('/sell', methods=['GET', 'POST'])
@student_required
def sell():
    student = db.session.get(Student, session['student_id'])
    if not (student.email_verified and student.phone_verified):
        flash('Before posting an item, verify your phone number. Your email is already verified.', 'warning')
        return redirect(url_for('profile', required=1, next='sell'))
    categories = Category.query.filter_by(active=True).order_by(Category.name).all()
    locations = Location.query.filter_by(active=True).order_by(Location.name).all()
    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()
        category_name = request.form.get('category', '').strip()
        location_id = request.form.get('location_id', type=int)
        condition = request.form.get('condition', '').strip()
        negotiable = request.form.get('negotiable') == 'yes'
        try: price = float(request.form.get('price', '0'))
        except ValueError: price = 0
        category = Category.query.filter_by(name=category_name, active=True).first()
        location = db.session.get(Location, location_id) if location_id else None
        files = [f for f in request.files.getlist('photos') if f and f.filename]
        required_specs = category_specs(category) if category else []
        spec_values = parse_specs_form(category) if category else {}
        missing_specs = [x['name'] for x in required_specs if x.get('required') and not spec_values.get(x['name'])]
        if not title or not description or not category or not location or not condition or price <= 0 or not files:
            flash('Complete the title, category, location, condition, price, description and at least one photo.', 'danger')
            return render_template('sell.html', categories=categories, locations=locations, selected_category=category_name)
        if missing_specs:
            flash('Please complete: ' + ', '.join(missing_specs), 'danger')
            return render_template('sell.html', categories=categories, locations=locations, selected_category=category_name)
        if len(files) > 6:
            flash('You can upload up to six photos per listing.', 'danger')
            return render_template('sell.html', categories=categories, locations=locations, selected_category=category_name)
        try:
            phone = normalize_mpesa_phone(student.phone)
            names = [save_upload(f, PRODUCT_UPLOADS) for f in files]
        except ValueError as e:
            flash(str(e), 'danger')
            return render_template('sell.html', categories=categories, locations=locations, selected_category=category_name)

        fee = listing_fee(price)
        listing = Listing(title=title, description=description, category=category.name, price=price, image_names='|'.join(names), seller_id=student.id, status='payment_pending', location_id=location.id, condition=condition, negotiable=negotiable, specifications=specs_json(spec_values), views=0)
        db.session.add(listing); db.session.flush()
        payment = Payment(listing_id=listing.id, student_id=student.id, amount=fee, phone=phone, status='initiated')
        db.session.add(payment); db.session.commit()

        if app.config['MPESA_BYPASS_STK']:
            payment.status = 'paid'; payment.result_code = 'TEST_BYPASS'; payment.result_description = 'Payment bypassed in local testing mode.'; listing.status = 'approved'; listing.new_until = datetime.utcnow() + timedelta(hours=24); db.session.commit()
            flash(f'Test payment bypassed. Your listing is now live in the marketplace (2% fee: KSh {fee:,}).', 'success')
            return redirect(url_for('home'))
        if not mpesa_configured():
            payment.status = 'failed'; payment.result_description = 'M-PESA is not configured.'; db.session.commit()
            flash('Your listing was saved but payment could not start because M-PESA is not configured. Add the Daraja settings, then retry the payment.', 'danger')
            return redirect(url_for('payment_page', payment_id=payment.id))
        try:
            initiate_stk_push(payment)
        except Exception as exc:
            app.logger.exception('M-PESA STK Push failed for payment %s', payment.id)
            payment.status = 'failed'; payment.result_description = str(exc)[:255]; db.session.commit()
            flash('We could not start the M-PESA STK Push. Check the phone number and Daraja configuration, then retry.', 'danger')
            return redirect(url_for('payment_page', payment_id=payment.id))
        flash(f'M-PESA payment prompt sent to {phone}. Approve KSh {fee:,} on your phone to publish your listing.', 'success')
        return redirect(url_for('payment_page', payment_id=payment.id))
    return render_template('sell.html', categories=categories, locations=locations)

@app.route('/payment/<int:payment_id>')
@student_required
def payment_page(payment_id):
    payment = db.session.get(Payment, payment_id) or abort(404)
    if payment.student_id != session['student_id']:
        abort(404)
    return render_template('payment.html', payment=payment, listing=payment.listing)

@app.route('/payment/<int:payment_id>/status')
@student_required
def payment_status(payment_id):
    payment = db.session.get(Payment, payment_id) or abort(404)
    if payment.student_id != session['student_id']:
        abort(404)
    return {
        'status': payment.status,
        'listing_status': payment.listing.status,
        'amount': payment.amount,
        'receipt': payment.mpesa_receipt,
        'message': payment.result_description or ''
    }

@app.route('/payment/<int:payment_id>/retry', methods=['POST'])
@student_required
def payment_retry(payment_id):
    payment = db.session.get(Payment, payment_id) or abort(404)
    if payment.student_id != session['student_id']:
        abort(404)
    if payment.status == 'paid' or payment.listing.status == 'approved':
        flash('This listing has already been paid and is live in the marketplace.', 'success')
        return redirect(url_for('payment_page', payment_id=payment.id))
    if payment.listing.status == 'rejected':
        flash('This listing was rejected and cannot be paid again.', 'warning')
        return redirect(url_for('home'))
    try:
        initiate_stk_push(payment)
    except Exception as exc:
        app.logger.exception('M-PESA retry failed for payment %s', payment.id)
        payment.status = 'failed'
        payment.result_description = str(exc)[:255]
        db.session.commit()
        flash('M-PESA retry failed. Check your Daraja configuration and try again.', 'danger')
    else:
        flash(f'A new M-PESA prompt was sent to {payment.phone}.', 'success')
    return redirect(url_for('payment_page', payment_id=payment.id))

@app.route('/mpesa/callback', methods=['POST'])
def mpesa_callback():
    payload = request.get_json(silent=True) or {}
    app.logger.info('Received M-PESA callback: %s', json.dumps(payload, default=str)[:5000])
    stk = payload.get('Body', {}).get('stkCallback', {})
    checkout_id = stk.get('CheckoutRequestID')
    if not checkout_id:
        return {'ResultCode': 0, 'ResultDesc': 'Accepted'}, 200

    payment = Payment.query.filter_by(checkout_request_id=checkout_id).first()
    if not payment:
        # Safaricom may retry callbacks; acknowledge unknown IDs without creating a payment.
        app.logger.warning('Unknown M-PESA CheckoutRequestID: %s', checkout_id)
        return {'ResultCode': 0, 'ResultDesc': 'Accepted'}, 200

    result_code = str(stk.get('ResultCode', ''))
    payment.result_code = result_code
    payment.result_description = stk.get('ResultDesc', '')
    payment.callback_payload = json.dumps(payload, default=str)[:20000]

    if result_code == '0':
        metadata = {}
        for item in stk.get('CallbackMetadata', {}).get('Item', []):
            if item.get('Name'):
                metadata[item['Name']] = item.get('Value')
        receipt = metadata.get('MpesaReceiptNumber')
        callback_amount = metadata.get('Amount')
        callback_phone = str(metadata.get('PhoneNumber', ''))
        # Never trust the browser for the amount: callback must match the stored payment.
        amount_matches = callback_amount is not None and Decimal(str(callback_amount)) == Decimal(str(payment.amount))
        phone_matches = not callback_phone or callback_phone == payment.phone
        if not amount_matches or not phone_matches:
            payment.status = 'failed'
            payment.result_description = 'M-PESA callback did not match the stored payment amount or phone number.'
            db.session.commit()
            app.logger.error('M-PESA callback mismatch for payment %s', payment.id)
            return {'ResultCode': 0, 'ResultDesc': 'Accepted'}, 200
        payment.status = 'paid'
        payment.mpesa_receipt = str(receipt or '')
        if payment.listing.status not in {'payment_pending', 'payment_failed'}:
            payment.result_description = 'Payment received after the listing had already been closed by an administrator.'
            db.session.commit()
            return {'ResultCode': 0, 'ResultDesc': 'Accepted'}, 200
        payment.listing.status = 'approved'
        payment.listing.new_until = datetime.utcnow() + timedelta(hours=24)
        db.session.commit()
    else:
        payment.status = 'cancelled' if result_code in {'1032', '1037'} else 'failed'
        payment.listing.status = 'payment_failed'
        db.session.commit()
    return {'ResultCode': 0, 'ResultDesc': 'Accepted'}, 200

@app.route('/listing/<int:listing_id>')
def listing_detail(listing_id):
    listing = db.session.get(Listing, listing_id) or abort(404)
    student_id = session.get('student_id')
    is_admin = bool(session.get('is_admin'))
    # Public visitors can only open live listings. Sellers/admins can inspect their own
    # listings, including sold/rejected items, without exposing those items publicly.
    if listing.status != 'approved' and student_id != listing.seller_id and not is_admin:
        abort(404)
    if student_id and student_id != listing.seller_id and not is_admin and listing.status == 'approved':
        # A view is counted once per student account for each listing. Returning to
        # the same product later with the same account does not increase the count.
        existing_view = ListingView.query.filter_by(listing_id=listing.id, student_id=student_id).first()
        if existing_view is None:
            db.session.add(ListingView(listing_id=listing.id, student_id=student_id))
            listing.views = (listing.views or 0) + 1
            remember_interest(student_id, 'category', listing.category, 2)
            if listing.location:
                remember_interest(student_id, 'location', listing.location.name, 1)
            for word in re.findall(r'[A-Za-z0-9]{3,}', (listing.title or '').lower())[:5]:
                remember_interest(student_id, 'keyword', word, 1)
            db.session.commit()
    blocked_by_me = bool(student_id and listing.seller_id != student_id and StudentBlock.query.filter_by(blocker_id=student_id, blocked_id=listing.seller_id).first())
    blocked_by_other = bool(student_id and listing.seller_id != student_id and StudentBlock.query.filter_by(blocker_id=listing.seller_id, blocked_id=student_id).first())
    blocked = blocked_by_me or blocked_by_other
    favorite = bool(student_id and listing.status == 'approved' and Bookmark.query.filter_by(student_id=student_id, listing_id=listing.id).first())
    category = Category.query.filter_by(name=listing.category).first()
    specs = {}
    try:
        raw_specs = json.loads(listing.specifications or '{}')
        if isinstance(raw_specs, dict): specs = raw_specs
    except Exception:
        specs = {}
    tips = category_tips(category) if category else DEFAULT_BUYING_TIPS['Other']
    return render_template('listing_detail.html', listing=listing, favorite=favorite, specs=specs, buying_tips=tips, blocked=blocked, blocked_by_me=blocked_by_me, blocked_by_other=blocked_by_other)

@app.route('/favorites')
@student_required
def favorites():
    q=request.args.get('q','').strip().lower()
    saved = Listing.query.join(Bookmark, Bookmark.listing_id == Listing.id).filter(Bookmark.student_id == session['student_id']).order_by(Bookmark.id.desc()).all()
    if q: saved=[item for item in saved if q in item.title.lower() or q in item.description.lower() or q in item.category.lower() or q in item.seller.username.lower()]
    return render_template('favorites.html', listings=saved, q=request.args.get('q',''))

@app.route('/favorite/<int:listing_id>', methods=['POST'])
@student_required
def toggle_favorite(listing_id):
    listing = db.session.get(Listing, listing_id) or abort(404)
    if listing.status != 'approved': abort(404)
    existing = Bookmark.query.filter_by(student_id=session['student_id'], listing_id=listing.id).first()
    if existing:
        db.session.delete(existing); state='removed'
    else:
        db.session.add(Bookmark(student_id=session['student_id'], listing_id=listing.id)); state='saved'
    db.session.commit(); flash(f'Favourite {state}.', 'success')
    return redirect(request.referrer or url_for('home'))

@app.route('/my-listings')
@student_required
def my_listings():
    listings = Listing.query.filter_by(seller_id=session['student_id']).order_by(Listing.id.desc()).all()
    return render_template('my_listings.html', listings=listings)

@app.route('/listing/<int:listing_id>/edit', methods=['GET', 'POST'])
@student_required
def edit_listing(listing_id):
    listing = db.session.get(Listing, listing_id) or abort(404)
    if listing.seller_id != session['student_id']: abort(404)
    if listing.status not in {'payment_pending', 'payment_failed'}:
        flash('Once payment is successful, listings cannot be edited.', 'warning'); return redirect(url_for('my_listings'))
    categories = Category.query.filter_by(active=True).order_by(Category.name).all()
    locations = Location.query.filter_by(active=True).order_by(Location.name).all()
    category = Category.query.filter_by(name=listing.category).first()
    if request.method == 'POST':
        title=request.form.get('title','').strip(); description=request.form.get('description','').strip(); category_name=request.form.get('category','').strip()
        location=db.session.get(Location, request.form.get('location_id', type=int)); condition=request.form.get('condition','').strip(); negotiable=request.form.get('negotiable')=='yes'
        category=Category.query.filter_by(name=category_name, active=True).first()
        if not title or not description or not category or not location or not condition:
            flash('Title, category, location, condition and description are required.', 'danger'); return render_template('edit_listing.html', listing=listing, categories=categories, locations=locations, category=category)
        spec_values=parse_specs_form(category); missing=[x['name'] for x in category_specs(category) if x.get('required') and not spec_values.get(x['name'])]
        if missing:
            flash('Please complete: '+', '.join(missing), 'danger'); return render_template('edit_listing.html', listing=listing, categories=categories, locations=locations, category=category)
        listing.title=title; listing.description=description; listing.category=category.name; listing.location_id=location.id; listing.condition=condition; listing.negotiable=negotiable; listing.specifications=specs_json(spec_values)
        files=[f for f in request.files.getlist('photos') if f and f.filename]
        if files:
            if len(files)>6:
                flash('You can upload up to six photos.', 'danger'); return render_template('edit_listing.html', listing=listing, categories=categories, locations=locations, category=category)
            try: listing.image_names='|'.join(save_upload(f, PRODUCT_UPLOADS) for f in files)
            except ValueError as e:
                flash(str(e),'danger'); return render_template('edit_listing.html', listing=listing, categories=categories, locations=locations, category=category)
        db.session.commit(); flash('Listing updated successfully.', 'success'); return redirect(url_for('my_listings'))
    existing_specs={}
    try: existing_specs=json.loads(listing.specifications or '{}')
    except Exception: existing_specs={}
    return render_template('edit_listing.html', listing=listing, categories=categories, locations=locations, category=category, existing_specs=existing_specs)

def permanently_delete_listing(listing):
    # Delete every child row first, then remove the listing with a direct SQL
    # DELETE. This avoids SQLAlchemy trying to NULL or otherwise synchronize
    # relationship rows that have already been removed, which can cause a
    # PostgreSQL foreign-key/internal-server error on production.
    listing_id = listing.id
    conversation_ids = [c.id for c in Conversation.query.filter_by(listing_id=listing_id).all()]

    if conversation_ids:
        ConversationRead.query.filter(ConversationRead.conversation_id.in_(conversation_ids)).delete(synchronize_session=False)
        ConversationUserState.query.filter(ConversationUserState.conversation_id.in_(conversation_ids)).delete(synchronize_session=False)
        Message.query.filter(Message.conversation_id.in_(conversation_ids)).delete(synchronize_session=False)
        Conversation.query.filter(Conversation.id.in_(conversation_ids)).delete(synchronize_session=False)

    ListingView.query.filter_by(listing_id=listing_id).delete(synchronize_session=False)
    Payment.query.filter_by(listing_id=listing_id).delete(synchronize_session=False)
    Bookmark.query.filter_by(listing_id=listing_id).delete(synchronize_session=False)
    Notification.query.filter(
        Notification.student_id == listing.seller_id,
        Notification.kind == 'listing',
        Notification.body.contains(listing.title)
    ).delete(synchronize_session=False)

    for filename in (listing.image_names or '').split('|'):
        if filename:
            try:
                (PRODUCT_UPLOADS / filename).unlink(missing_ok=True)
            except Exception:
                pass

    # Use a direct database DELETE for the parent row after all known foreign
    # key children have been removed. The transaction is still controlled by
    # the caller, so commit/rollback behavior is unchanged.
    db.session.execute(
        db.text('DELETE FROM listing WHERE id = :listing_id'),
        {'listing_id': listing_id}
    )

@app.route('/listing/<int:listing_id>/delete', methods=['POST'])
@student_required
def delete_listing(listing_id):
    listing=db.session.get(Listing, listing_id) or abort(404)
    if listing.seller_id != session['student_id']: abort(404)
    title = listing.title
    permanently_delete_listing(listing)
    db.session.commit()
    flash(f'Listing â€œ{title}â€ was permanently deleted.', 'success')
    return redirect(url_for('my_listings'))

@app.route('/listing/<int:listing_id>/sold', methods=['POST'])
@student_required
def mark_listing_sold(listing_id):
    listing=db.session.get(Listing, listing_id) or abort(404)
    if listing.seller_id != session['student_id']: abort(404)
    if listing.status != 'approved':
        flash('Only an active marketplace listing can be marked as sold.', 'warning')
    else:
        listing.status='sold'; db.session.commit(); flash('Listing marked as sold.', 'success')
    return redirect(url_for('my_listings'))

@app.route('/listing/<int:listing_id>/available', methods=['POST'])
@student_required
def mark_listing_available(listing_id):
    listing=db.session.get(Listing, listing_id) or abort(404)
    if listing.seller_id != session['student_id']: abort(404)
    if listing.status != 'sold':
        flash('Only a sold listing can be marked as available again.', 'warning')
    else:
        listing.status='approved'
        listing.new_until = datetime.utcnow()  # Reactivated listings never become NEW again.
        db.session.commit()
        flash('Listing is available again. No new listing fee was charged.', 'success')
    return redirect(url_for('my_listings'))

@app.route('/inbox')
@student_required
def inbox():
    sid=session['student_id']
    q=request.args.get('q','').strip().lower()
    conversations = Conversation.query.filter((Conversation.buyer_id == sid) | (Conversation.seller_id == sid)).order_by(Conversation.updated_at.desc()).all()
    visible_conversations=[]
    for c in conversations:
        state = conversation_user_state(c.id, sid)
        if state and state.hidden:
            latest = Message.query.filter_by(conversation_id=c.id).order_by(Message.id.desc()).first()
            if not latest or latest.sender_id == sid or latest.id <= (state.cleared_through_message_id or 0):
                continue
            state.hidden = False
    db.session.commit()
    conversations=[c for c in conversations if not (conversation_user_state(c.id, sid) and conversation_user_state(c.id, sid).hidden)]
    if q:
        conversations=[c for c in conversations if q in c.listing.title.lower() or q in (c.seller if c.buyer_id==sid else c.buyer).username.lower() or (c.messages[-1].body.lower() if c.messages else '').find(q)>=0]
    # Visiting Inbox clears only the GLOBAL new-message badge.
    # Per-conversation unread counts remain unchanged until that conversation is opened.
    mark_global_inbox_seen(sid)
    for c in conversations:
        other = c.seller if c.buyer_id == sid else c.buyer
        read_state = ConversationRead.query.filter_by(conversation_id=c.id, student_id=sid).first()
        last_read_id = read_state.last_read_message_id if read_state else 0
        user_state = conversation_user_state(c.id, sid)
        cleared_through = user_state.cleared_through_message_id if user_state else 0
        visible_for_me = [m for m in c.messages if m.id > (cleared_through or 0)]
        c.inbox_total_messages = len(visible_for_me)
        c.inbox_my_messages = sum(1 for m in visible_for_me if m.sender_id == sid)
        c.inbox_other_messages = sum(1 for m in visible_for_me if m.sender_id == other.id)
        c.inbox_unread_messages = sum(1 for m in visible_for_me if m.sender_id != sid and m.id > last_read_id)
        c.inbox_last_message = visible_for_me[-1] if visible_for_me else None
        c.inbox_blocked_by_me = bool(StudentBlock.query.filter_by(blocker_id=sid, blocked_id=other.id).first())
        c.inbox_blocked_by_other = bool(StudentBlock.query.filter_by(blocker_id=other.id, blocked_id=sid).first())
    return render_template('inbox.html', conversations=conversations, current_id=sid, q=request.args.get('q',''))

@app.route('/inbox/<int:conversation_id>', methods=['GET','POST'])
@student_required
def conversation_view(conversation_id):
    conversation=db.session.get(Conversation, conversation_id) or abort(404)
    if session['student_id'] not in {conversation.buyer_id, conversation.seller_id}: abort(404)
    blocked_by_me, blocked_by_other, other_id = block_state_for(conversation, session['student_id'])
    blocked = blocked_by_me or blocked_by_other
    if request.method=='POST':
        if blocked:
            flash('This conversation is blocked. You cannot send messages.', 'warning')
            return redirect(url_for('conversation_view', conversation_id=conversation.id))
        user_state = conversation_user_state(conversation.id, session['student_id'], create=True)
        user_state.hidden = False
        body=request.form.get('body','').strip()
        image_file=request.files.get('image') or request.files.get('camera_image')
        image_name=None
        try:
            image_name=save_message_image(image_file) if image_file and image_file.filename else None
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(url_for('conversation_view', conversation_id=conversation.id))
        if not body and not image_name:
            return redirect(url_for('conversation_view', conversation_id=conversation.id))
        msg=Message(conversation_id=conversation.id,sender_id=session['student_id'],body=body,image_name=image_name)
        db.session.add(msg); db.session.flush(); conversation.updated_at=datetime.utcnow()
        db.session.commit(); return redirect(url_for('conversation_view', conversation_id=conversation.id))
    # Mark this conversation read for this student only. Other unopened conversations retain their own counts.
    visible_messages = visible_messages_for(conversation, session['student_id'])
    latest_message = visible_messages[-1] if visible_messages else None
    read_state = ConversationRead.query.filter_by(conversation_id=conversation.id, student_id=session['student_id']).first()
    previous_last_read_id = read_state.last_read_message_id if read_state else 0
    focus_message = next((m for m in visible_messages if m.sender_id != session['student_id'] and m.id > previous_last_read_id), None)
    if not read_state:
        read_state = ConversationRead(conversation_id=conversation.id, student_id=session['student_id'], last_read_message_id=latest_message.id if latest_message else 0)
        db.session.add(read_state)
    else:
        read_state.last_read_message_id = latest_message.id if latest_message else read_state.last_read_message_id
    db.session.commit()
    other=conversation.seller if session['student_id']==conversation.buyer_id else conversation.buyer
    return render_template('conversation.html', conversation=conversation, visible_messages=visible_messages, other=other, current_id=session['student_id'], focus_message_id=(focus_message.id if focus_message else None), blocked=blocked, blocked_by_me=blocked_by_me, blocked_by_other=blocked_by_other, draft=request.args.get('draft',''))

@app.route('/message/<int:listing_id>', methods=['GET','POST'])
@student_required
def start_message(listing_id):
    """Open a chat and prepare the suggested message; never send it automatically."""
    listing=db.session.get(Listing, listing_id) or abort(404)
    if listing.status != 'approved': abort(404)
    if listing.seller_id == session['student_id']:
        flash('This is your own listing.','warning')
        return redirect(url_for('listing_detail', listing_id=listing.id))
    if is_blocked_between(session['student_id'], listing.seller_id):
        flash('You cannot message this student because the conversation is blocked.', 'warning')
        return redirect(url_for('listing_detail', listing_id=listing.id))
    conversation=Conversation.query.filter_by(listing_id=listing.id, buyer_id=session['student_id']).first()
    if not conversation:
        conversation=Conversation(listing_id=listing.id,buyer_id=session['student_id'],seller_id=listing.seller_id)
        db.session.add(conversation)
        db.session.flush()
    user_state=conversation_user_state(conversation.id, session['student_id'], create=True)
    user_state.hidden=False
    db.session.commit()
    # The suggested text is only a draft in the reply box. It is not a Message row.
    draft=request.values.get('body','').strip()
    target=url_for('conversation_view', conversation_id=conversation.id)
    if draft:
        target += '?draft=' + quote(draft)
    return redirect(target)

@app.route('/student/<int:student_id>/unblock', methods=['POST'])
@student_required
def unblock_student(student_id):
    if student_id == session['student_id']:
        abort(400)
    StudentBlock.query.filter_by(blocker_id=session['student_id'], blocked_id=student_id).delete(synchronize_session=False)
    db.session.commit()
    flash('Student unblocked. Chat and calls are available again.', 'success')
    return redirect(request.referrer or url_for('home'))

@app.route('/conversation/<int:conversation_id>/action', methods=['POST'])
@student_required
def conversation_action(conversation_id):
    conversation=db.session.get(Conversation,conversation_id) or abort(404)
    sid=session['student_id']
    if sid not in {conversation.buyer_id,conversation.seller_id}: abort(404)
    other_id=conversation.seller_id if conversation.buyer_id==sid else conversation.buyer_id
    action=request.form.get('action','').strip().lower()
    state=conversation_user_state(conversation.id, sid, create=True)
    latest=Message.query.filter_by(conversation_id=conversation.id).order_by(Message.id.desc()).first()
    if action=='clear':
        state.cleared_through_message_id = latest.id if latest else state.cleared_through_message_id
        state.hidden = False
        read_state = ConversationRead.query.filter_by(conversation_id=conversation.id, student_id=sid).first()
        if not read_state:
            read_state = ConversationRead(conversation_id=conversation.id, student_id=sid, last_read_message_id=latest.id if latest else 0)
            db.session.add(read_state)
        else:
            read_state.last_read_message_id = latest.id if latest else read_state.last_read_message_id
        db.session.commit()
        flash('Your chat history was cleared. The other student still has their messages.', 'success')
    elif action=='delete':
        # Private delete: remove the conversation from THIS student's Inbox
        # without deleting Conversation/Message rows. The other participant
        # keeps the existing chat history and a future incoming message can
        # revive the conversation for this student.
        state.cleared_through_message_id = latest.id if latest else (state.cleared_through_message_id or 0)
        state.hidden = True
        read_state = ConversationRead.query.filter_by(conversation_id=conversation.id, student_id=sid).first()
        if not read_state:
            db.session.add(ConversationRead(conversation_id=conversation.id, student_id=sid, last_read_message_id=latest.id if latest else 0))
        elif latest and (read_state.last_read_message_id or 0) < latest.id:
            read_state.last_read_message_id = latest.id
        db.session.commit()
        flash('Conversation removed from your Inbox. Existing messages remain available to the other student.', 'success')
    elif action=='block':
        if not StudentBlock.query.filter_by(blocker_id=sid,blocked_id=other_id).first():
            db.session.add(StudentBlock(blocker_id=sid,blocked_id=other_id))
        db.session.commit()
        flash('Student blocked. Chat and calls are now disabled.', 'success')
    elif action=='unblock':
        StudentBlock.query.filter_by(blocker_id=sid,blocked_id=other_id).delete(synchronize_session=False)
        db.session.commit()
        flash('Student unblocked. Chat and calls are available again.', 'success')
    else:
        abort(400)
    return redirect(url_for('inbox'))

@app.route('/api/inbox-clear-unread', methods=['POST'])
@student_required
def inbox_clear_unread():
    sid = session['student_id']
    conversations = Conversation.query.filter(
        (Conversation.buyer_id == sid) | (Conversation.seller_id == sid)
    ).all()
    for conversation in conversations:
        latest_message = Message.query.filter_by(conversation_id=conversation.id).order_by(Message.id.desc()).first()
        latest_id = latest_message.id if latest_message else 0
        read_state = ConversationRead.query.filter_by(
            conversation_id=conversation.id, student_id=sid
        ).first()
        if not read_state:
            db.session.add(ConversationRead(
                conversation_id=conversation.id,
                student_id=sid,
                last_read_message_id=latest_id,
            ))
        else:
            read_state.last_read_message_id = latest_id

    Notification.query.filter_by(
        student_id=sid, kind='message', is_read=False
    ).update({'is_read': True}, synchronize_session=False)
    db.session.commit()
    return {'ok': True}

@app.route('/api/inbox-state')
@student_required
def inbox_state():
    sid=session['student_id']
    on_inbox = request.args.get('inbox') == '1'
    conversations = Conversation.query.filter((Conversation.buyer_id == sid) | (Conversation.seller_id == sid)).order_by(Conversation.updated_at.desc()).all()
    state={}
    for c in conversations:
        user_state = conversation_user_state(c.id, sid)
        if user_state and user_state.hidden:
            latest_any = Message.query.filter_by(conversation_id=c.id).order_by(Message.id.desc()).first()
            if latest_any and latest_any.sender_id != sid and latest_any.id > (user_state.cleared_through_message_id or 0):
                # A genuinely new incoming message revives a conversation that this user
                # previously deleted/hidden. It must appear live in Inbox without refresh.
                user_state.hidden = False
            else:
                if not latest_any or latest_any.sender_id == sid or latest_any.id <= (user_state.cleared_through_message_id or 0):
                    continue
        read_state = ConversationRead.query.filter_by(conversation_id=c.id, student_id=sid).first()
        last_read_id = read_state.last_read_message_id if read_state else 0
        cleared_through = user_state.cleared_through_message_id if user_state else 0
        visible = Message.query.filter(
            Message.conversation_id == c.id,
            Message.id > (cleared_through or 0)
        ).order_by(Message.id.asc()).all()
        latest = visible[-1] if visible else None
        other_id = c.seller_id if c.buyer_id == sid else c.buyer_id
        other = db.session.get(Student, other_id)
        body = (latest.body or '').strip() if latest else ''
        preview = body if body else ('ðŸ“· Photo' if latest and latest.image_name else 'Start the conversation about this listing.')
        if len(preview) > 64:
            preview = preview[:61].rstrip() + 'â€¦'
        state[str(c.id)] = {
            'unread': sum(1 for m in visible if m.sender_id != sid and m.id > last_read_id),
            'total': len(visible),
            'latest_id': latest.id if latest else 0,
            'preview': preview,
            'listing_title': c.listing.title,
            'listing_status': c.listing.status,
            'username': other.username if other else '',
            'full_name': other.full_name if other else '',
            'profile_picture': other.profile_picture if other else None,
            'profile_image_url': (url_for('profile_image', filename=other.profile_picture) if other and other.profile_picture else None),
            'blocked_by_me': bool(StudentBlock.query.filter_by(blocker_id=sid, blocked_id=other_id).first()),
            'blocked_by_other': bool(StudentBlock.query.filter_by(blocker_id=other_id, blocked_id=sid).first()),
        }
    # While the Inbox page is open, newly arriving messages are considered seen
    # for the GLOBAL badge. Conversation-specific unread counts remain unchanged
    # until that conversation is actually opened.
    if on_inbox:
        mark_global_inbox_seen(sid)
        message_count = 0
    else:
        message_count = global_inbox_new_count(sid)
    return {'message_count': message_count, 'conversations': state}

@app.route('/api/conversation/<int:conversation_id>/state')
@student_required
def conversation_state(conversation_id):
    c=db.session.get(Conversation,conversation_id) or abort(404)
    if session['student_id'] not in {c.buyer_id,c.seller_id}: abort(404)
    blocked_by_me, blocked_by_other, other_id = block_state_for(c, session['student_id'])
    blocked=blocked_by_me or blocked_by_other
    sid=session['student_id']
    visible_messages=visible_messages_for(c, sid)
    messages=[{'id':m.id,'body':m.body or '','image_name':m.image_name,'image_url':(url_for('message_image', filename=m.image_name) if m.image_name else None),'download_url':(url_for('download_message_image', message_id=m.id) if m.image_name else None),'sender_id':m.sender_id,'sender':m.sender.username,'profile_picture':m.sender.profile_picture,'profile_image_url':(url_for('profile_image', filename=m.sender.profile_picture) if m.sender.profile_picture else None),'time':eat_time(m.created_at)} for m in visible_messages]
    other_id=c.seller_id if sid==c.buyer_id else c.buyer_id
    listing_status = c.listing.status if c.listing else 'unknown'

    # While the student is actively inside this conversation, every incoming
    # message that appears through polling is immediately considered read.
    # This keeps the per-conversation badge at zero when they leave the chat.
    latest_incoming = next((m for m in reversed(visible_messages) if m.sender_id != sid), None)
    changed=False
    if latest_incoming:
        read_state=ConversationRead.query.filter_by(conversation_id=c.id, student_id=sid).first()
        if not read_state:
            db.session.add(ConversationRead(conversation_id=c.id, student_id=sid, last_read_message_id=latest_incoming.id))
            changed=True
        elif (read_state.last_read_message_id or 0) < latest_incoming.id:
            read_state.last_read_message_id=latest_incoming.id
            changed=True

    # Messages received while the user is already inside the chat must not
    # become a global Inbox badge when they leave. Mark the global Inbox
    # position as seen at the same time as the conversation is read.
    latest_global_id=db.session.query(db.func.max(Message.id)).join(
        Conversation, Message.conversation_id == Conversation.id
    ).filter(
        (Conversation.buyer_id == sid) | (Conversation.seller_id == sid)
    ).scalar() or 0
    inbox_seen=InboxSeen.query.filter_by(student_id=sid).first()
    if not inbox_seen:
        db.session.add(InboxSeen(student_id=sid, last_seen_message_id=latest_global_id))
        changed=True
    elif latest_global_id > (inbox_seen.last_seen_message_id or 0):
        inbox_seen.last_seen_message_id=latest_global_id
        changed=True
    if changed:
        db.session.commit()

    state=typing_state.get(conversation_id)
    typing=bool(not blocked and state and state[0]!=sid and (datetime.utcnow()-state[1]).total_seconds()<4)
    return {'messages':messages,'typing':typing,'blocked':blocked,'blocked_by_me':blocked_by_me,'blocked_by_other':blocked_by_other,'listing_status':listing_status,'listing_title':c.listing.title if c.listing else ''}

@app.route('/api/conversation/<int:conversation_id>/typing', methods=['POST'])
@student_required
def conversation_typing(conversation_id):
    c=db.session.get(Conversation,conversation_id) or abort(404)
    if session['student_id'] not in {c.buyer_id,c.seller_id}: abort(404)
    if conversations_are_blocked(c): return {'ok':False,'blocked':True}
    payload=request.get_json(silent=True) or {}
    if payload.get('typing', True):
        typing_state[conversation_id]=(session['student_id'],datetime.utcnow())
    elif typing_state.get(conversation_id, (None,None))[0] == session['student_id']:
        typing_state.pop(conversation_id, None)
    return {'ok':True}

@app.route('/notifications')
@student_required
def notifications():
    items=Notification.query.filter_by(student_id=session['student_id']).filter(Notification.kind != 'message').order_by(Notification.id.desc()).all()
    Notification.query.filter_by(student_id=session['student_id'],is_read=False).update({'is_read':True},synchronize_session=False); db.session.commit()
    return render_template('notifications.html', notifications=items)

@app.route('/notifications/read', methods=['POST'])
@student_required
def notifications_read():
    Notification.query.filter_by(student_id=session['student_id'],is_read=False).filter(Notification.kind != 'message').update({'is_read':True},synchronize_session=False); db.session.commit(); return {'ok':True}

@app.route('/bookmarks')
@student_required
def bookmarks():
    return redirect(url_for('favorites'))

@app.route('/uploads/products/<path:filename>')
def product_image(filename): return send_from_directory(PRODUCT_UPLOADS, filename)

@app.route('/uploads/profiles/<path:filename>')
def profile_image(filename): return send_from_directory(PROFILE_UPLOADS, filename)

@app.route('/uploads/messages/<path:filename>')
@student_required
def message_image(filename): return send_from_directory(MESSAGE_UPLOADS, filename)

@app.route('/message/<int:message_id>/download')
@student_required
def download_message_image(message_id):
    message = db.session.get(Message, message_id) or abort(404)
    conversation = db.session.get(Conversation, message.conversation_id) or abort(404)
    if session['student_id'] not in {conversation.buyer_id, conversation.seller_id}:
        abort(403)
    if not message.image_name:
        abort(404)
    return send_from_directory(
        MESSAGE_UPLOADS,
        message.image_name,
        as_attachment=True,
        download_name=f'CampusLoop-photo-{message.id}.{message.image_name.rsplit(".", 1)[-1]}'
    )

@app.route('/contact-us')
@student_required
def contact_us():
    contact = SiteSetting.query.first()
    return render_template('contact_us.html', contact=contact)

# Admin pages intentionally use a separate layout with no marketplace navigation.
@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if request.method == 'POST':
        if request.form.get('username') == app.config['ADMIN_USERNAME'] and request.form.get('password') == app.config['ADMIN_PASSWORD']:
            session.clear(); session['is_admin'] = True; return redirect(url_for('admin_dashboard'))
        flash('Invalid administrator credentials.', 'danger')
    return render_template('admin_login.html')

@app.route('/admin/logout')
@admin_required
def admin_logout():
    session.clear(); return redirect(url_for('admin_login'))

@app.route('/admin')
@admin_required
def admin_dashboard():
    return render_template('admin_dashboard.html', students=Student.query.order_by(Student.id.desc()).all(), listings=Listing.query.order_by(Listing.id.desc()).all())

@app.route('/admin/communication', methods=['GET', 'POST'])
@admin_required
def admin_communication():
    students = Student.query.filter(Student.email.isnot(None), Student.email != '').order_by(Student.full_name.asc()).all()
    if request.method == 'POST':
        subject = request.form.get('subject', '').strip()
        body = request.form.get('body', '').strip()
        recipients = [x.strip().lower() for x in request.form.getlist('recipients') if x.strip()]
        if not subject or not body:
            flash('Subject and message body are required.', 'danger')
            return render_template('admin_communication.html', students=students, selected_recipients=recipients, subject=subject, body=body)
        if not recipients:
            flash('Select at least one student to receive the email.', 'danger')
            return render_template('admin_communication.html', students=students, selected_recipients=recipients, subject=subject, body=body)
        if len(subject) > 200:
            flash('Subject is too long.', 'danger')
            return render_template('admin_communication.html', students=students, selected_recipients=recipients, subject=subject, body=body)

        max_total = 10 * 1024 * 1024
        total = 0
        attachments = []
        inline_html = ''
        files = [f for f in request.files.getlist('attachments') if f and f.filename]
        for index, file in enumerate(files, start=1):
            raw = file.read()
            total += len(raw)
            if total > max_total:
                flash('Attachments are too large. Please keep the total size at 10 MB or less.', 'danger')
                return render_template('admin_communication.html', students=students, selected_recipients=recipients, subject=subject, body=body)
            name = secure_filename(file.filename) or f'attachment-{index}'
            mime = (file.mimetype or '').lower()
            is_image = mime.startswith('image/') or name.rsplit('.', 1)[-1].lower() in {'jpg','jpeg','png','gif','webp'}
            content = base64.b64encode(raw).decode('ascii')
            attachments.append({'name': name, 'content': content})
            if is_image:
                inline_html += f'<div style="margin:14px 0;padding:10px 12px;background:#f5f8f6;border-radius:10px"><strong>Photo attached:</strong> {escape(name)}</div>'

        signature = "\n\nKind regards,\nCampusLoop Team"
        final_body = body + signature
        safe_body = escape(body).replace('\n', '<br>')
        html = f'''<div style="font-family:Arial,sans-serif;max-width:680px;margin:auto;color:#17342b;line-height:1.6"><div style="background:#123d31;color:#fff;padding:22px 24px;border-radius:16px 16px 0 0"><h2 style="margin:0">CampusLoop</h2></div><div style="padding:24px;background:#fff;border:1px solid #e6ece9;border-top:0;border-radius:0 0 16px 16px"><div>{safe_body}</div>{inline_html}<p style="margin-top:28px">Kind regards,<br><strong>CampusLoop Team</strong></p></div></div>'''
        sent = 0
        failed = 0
        for recipient in recipients:
            if send_email(recipient, subject, final_body, html, attachments=attachments):
                sent += 1
            else:
                failed += 1
        if sent:
            flash(f'Communication sent successfully to {sent} recipient(s).' + (f' {failed} email(s) could not be delivered.' if failed else ''), 'success' if not failed else 'warning')
        else:
            flash('The email could not be delivered. Check your Brevo configuration and try again.', 'danger')
        return redirect(url_for('admin_communication'))
    return render_template('admin_communication.html', students=students, selected_recipients=[], subject='', body='')

@app.route('/admin/contact', methods=['GET', 'POST'])
@admin_required
def admin_contact():
    contact = SiteSetting.query.first()
    if not contact:
        contact = SiteSetting()
        db.session.add(contact)
        db.session.flush()
    if request.method == 'POST':
        phone = request.form.get('support_phone', '').strip()
        email = request.form.get('support_email', '').strip().lower()
        if len(phone) > 80:
            flash('Phone number is too long.', 'danger')
            return redirect(url_for('admin_contact'))
        if len(email) > 160:
            flash('Email address is too long.', 'danger')
            return redirect(url_for('admin_contact'))
        if email and ('@' not in email or ' ' in email):
            flash('Please enter a valid support email address.', 'danger')
            return redirect(url_for('admin_contact'))
        contact.support_phone = phone or None
        contact.support_email = email or None
        db.session.commit()
        flash('Contact details updated. Students will now see the new details.', 'success')
        return redirect(url_for('admin_contact'))
    return render_template('admin_contact.html', contact=contact)

@app.route('/banner-image/<path:filename>')
def banner_image(filename):
    # Banner files live alongside other persistent user uploads, not in the deployable code directory.
    return send_from_directory(BANNER_UPLOADS, filename)

@app.route('/admin/banners', methods=['GET', 'POST'])
@admin_required
def admin_banners():
    categories = Category.query.order_by(Category.name).all()
    if request.method == 'POST':
        action = request.form.get('action', 'add')
        banner_id = request.form.get('banner_id', type=int)
        banner = db.session.get(Banner, banner_id) if banner_id else None
        if action in {'add', 'edit'}:
            headline = request.form.get('headline', '').strip()
            description = request.form.get('description', '').strip()
            category = request.form.get('category', '').strip()
            if action == 'edit' and not banner:
                abort(404)
            if not headline or len(headline) > 120 or len(description) > 240:
                flash('Enter a headline (up to 120 characters) and description (up to 240 characters).', 'danger')
                return redirect(url_for('admin_banners'))
            if not category or (not Category.query.filter_by(name=category).first() and not (banner and category == banner.category)):
                flash('Choose a valid marketplace category for this banner.', 'danger')
                return redirect(url_for('admin_banners'))
            upload = request.files.get('photo')
            new_image = None
            if upload and upload.filename:
                try:
                    new_image = save_upload(upload, BANNER_UPLOADS)
                except ValueError as exc:
                    flash(str(exc), 'danger')
                    return redirect(url_for('admin_banners'))
            if action == 'add' and not new_image:
                flash('Choose a banner photo to upload.', 'danger')
                return redirect(url_for('admin_banners'))
            if action == 'add':
                banner = Banner(headline=headline, description=description, category=category,
                                image_name=new_image, sort_order=(db.session.query(db.func.max(Banner.sort_order)).scalar() or 0) + 1)
                db.session.add(banner)
                flash('Banner added to the homepage slider.', 'success')
            else:
                banner.headline = headline
                banner.description = description
                banner.category = category
                if new_image:
                    old_image = banner.image_name
                    banner.image_name = new_image
                    if old_image:
                        (BANNER_UPLOADS / old_image).unlink(missing_ok=True)
                flash('Banner updated. The homepage will show the new details and photo.', 'success')
            db.session.commit()
        elif action == 'toggle':
            if not banner: abort(404)
            banner.active = not banner.active
            db.session.commit()
            flash('Banner ' + ('activated.' if banner.active else 'hidden from the homepage.'), 'success')
        elif action == 'delete':
            if not banner: abort(404)
            image_path = BANNER_UPLOADS / banner.image_name
            db.session.delete(banner)
            db.session.commit()
            image_path.unlink(missing_ok=True)
            flash('Banner deleted.', 'success')
        return redirect(url_for('admin_banners'))
    banners = Banner.query.order_by(Banner.sort_order, Banner.id).all()
    return render_template('admin_banners.html', banners=banners, categories=categories)

@app.route('/admin/categories', methods=['GET', 'POST'])
@admin_required
def admin_categories():
    if request.method == 'POST':
        action=request.form.get('action','add')
        name=request.form.get('name','').strip()
        if action == 'add':
            if not name or len(name)>80: flash('Enter a category name of 1â€“80 characters.', 'danger')
            elif Category.query.filter(db.func.lower(Category.name)==name.lower()).first(): flash('That category already exists.', 'warning')
            else:
                specs=[]
                for line in request.form.get('specifications','').splitlines():
                    parts=[x.strip() for x in line.split('|')]
                    if parts and parts[0]: specs.append({'name':parts[0], 'type':parts[1] if len(parts)>1 and parts[1] in {'text','number','textarea'} else 'text', 'required':len(parts)>2 and parts[2].lower() in {'yes','true','required'}})
                tips=[x.strip() for x in request.form.get('buying_tips','').splitlines() if x.strip()]
                db.session.add(Category(name=name, specifications=specs_json(specs), buying_tips=json.dumps(tips, ensure_ascii=False))); db.session.commit(); flash('Category added.', 'success')
        elif action == 'edit':
            category=db.session.get(Category, request.form.get('category_id', type=int)) or abort(404)
            if not name or len(name)>80: flash('Enter a category name of 1â€“80 characters.', 'danger')
            elif Category.query.filter(db.func.lower(Category.name)==name.lower(), Category.id!=category.id).first(): flash('That category name already exists.', 'warning')
            else:
                specs=[]
                for line in request.form.get('specifications','').splitlines():
                    parts=[x.strip() for x in line.split('|')]
                    if parts and parts[0]: specs.append({'name':parts[0], 'type':parts[1] if len(parts)>1 and parts[1] in {'text','number','textarea'} else 'text', 'required':len(parts)>2 and parts[2].lower() in {'yes','true','required'}})
                tips=[x.strip() for x in request.form.get('buying_tips','').splitlines() if x.strip()]
                category.name=name; category.specifications=specs_json(specs); category.buying_tips=json.dumps(tips, ensure_ascii=False); db.session.commit(); flash('Category updated.', 'success')
        return redirect(url_for('admin_categories'))
    return render_template('admin_categories.html', categories=Category.query.order_by(Category.name).all())

@app.route('/admin/category/<int:category_id>/toggle', methods=['POST'])
@admin_required
def admin_category_toggle(category_id):
    category = db.session.get(Category, category_id) or abort(404)
    category.active = not category.active; db.session.commit()
    flash(f'Category {category.name} is now {"visible" if category.active else "hidden"} to students.', 'success')
    return redirect(url_for('admin_categories'))

@app.route('/admin/category/<int:category_id>/delete', methods=['POST'])
@admin_required
def admin_category_delete(category_id):
    category=db.session.get(Category, category_id) or abort(404)
    if Listing.query.filter_by(category=category.name).first():
        category.active=False; db.session.commit(); flash('This category is already used by listings, so it was hidden instead of deleted to preserve history.', 'warning')
    else:
        db.session.delete(category); db.session.commit(); flash('Category deleted.', 'success')
    return redirect(url_for('admin_categories'))

@app.route('/admin/locations', methods=['GET', 'POST'])
@admin_required
def admin_locations():
    if request.method == 'POST':
        action=request.form.get('action','add'); name=request.form.get('name','').strip()
        if action=='add':
            if not name or len(name)>80: flash('Enter a location name of 1â€“80 characters.', 'danger')
            elif Location.query.filter(db.func.lower(Location.name)==name.lower()).first(): flash('That location already exists.', 'warning')
            else: db.session.add(Location(name=name)); db.session.commit(); flash('Location added.', 'success')
        elif action=='edit':
            location=db.session.get(Location, request.form.get('location_id', type=int)) or abort(404)
            if not name or len(name)>80: flash('Enter a location name of 1â€“80 characters.', 'danger')
            elif Location.query.filter(db.func.lower(Location.name)==name.lower(), Location.id!=location.id).first(): flash('That location already exists.', 'warning')
            else: location.name=name; db.session.commit(); flash('Location updated.', 'success')
        return redirect(url_for('admin_locations'))
    return render_template('admin_locations.html', locations=Location.query.order_by(Location.name).all())

@app.route('/admin/location/<int:location_id>/toggle', methods=['POST'])
@admin_required
def admin_location_toggle(location_id):
    location=db.session.get(Location, location_id) or abort(404); location.active=not location.active; db.session.commit(); flash(f'Location {location.name} is now {"visible" if location.active else "hidden"}.', 'success'); return redirect(url_for('admin_locations'))

@app.route('/admin/location/<int:location_id>/delete', methods=['POST'])
@admin_required
def admin_location_delete(location_id):
    location=db.session.get(Location, location_id) or abort(404)
    if Listing.query.filter_by(location_id=location.id).first():
        location.active=False; db.session.commit(); flash('This location is already used by listings, so it was hidden instead of deleted to preserve history.', 'warning')
    else:
        db.session.delete(location); db.session.commit(); flash('Location deleted.', 'success')
    return redirect(url_for('admin_locations'))

@app.route('/admin/student/<int:student_id>/<action>', methods=['POST'])
@admin_required
def admin_student_action(student_id, action):
    student = db.session.get(Student, student_id) or abort(404)
    if action == 'delete':
        username = student.username
        listings = Listing.query.filter_by(seller_id=student.id).all()
        conversations = Conversation.query.filter((Conversation.buyer_id == student.id) | (Conversation.seller_id == student.id)).all()
        for conversation in conversations:
            # Remove per-participant inbox/read state before deleting its conversation.
            ConversationRead.query.filter_by(conversation_id=conversation.id).delete(synchronize_session=False)
            ConversationUserState.query.filter_by(conversation_id=conversation.id).delete(synchronize_session=False)
            db.session.delete(conversation)
        db.session.flush()
        for listing in listings:
            ListingView.query.filter_by(listing_id=listing.id).delete(synchronize_session=False)
            Payment.query.filter_by(listing_id=listing.id).delete(synchronize_session=False)
            Bookmark.query.filter_by(listing_id=listing.id).delete(synchronize_session=False)
            Notification.query.filter_by(student_id=listing.seller_id).delete(synchronize_session=False)
            for filename in (listing.image_names or '').split('|'):
                if filename:
                    try: (PRODUCT_UPLOADS / filename).unlink(missing_ok=True)
                    except Exception: pass
            db.session.delete(listing)
        # Clear every student-owned row that has a foreign key to student.id.
        # ListingView rows include listings viewed by this student, not only listings they own.
        ListingView.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        Bookmark.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        Payment.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        Notification.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        InboxSeen.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        StudentInterest.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        StudentMarketplaceState.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        StudentBlock.query.filter(
            (StudentBlock.blocker_id == student.id) | (StudentBlock.blocked_id == student.id)
        ).delete(synchronize_session=False)
        ConversationUserState.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        ConversationRead.query.filter_by(student_id=student.id).delete(synchronize_session=False)
        Message.query.filter_by(sender_id=student.id).delete(synchronize_session=False)
        if student.profile_picture:
            try: (PROFILE_UPLOADS / student.profile_picture).unlink(missing_ok=True)
            except Exception: pass
        db.session.delete(student)
        db.session.flush()  # Execute the parent-row DELETE before showing a success message.
        db.session.commit()
        flash(f'{username} account and all associated listings, messages, favourites and notifications were permanently deleted.', 'success')
        return redirect(url_for('admin_dashboard'))
    if action not in {'suspend', 'restore'}: abort(404)
    previous = student.status
    student.status = 'approved' if action == 'restore' else 'suspended'
    db.session.commit()
    if action == 'suspend' and previous != 'suspended':
        send_notice(student, 'Account suspended', 'An administrator has suspended your CampusLoop account. Posting and account access are disabled. Contact support if you believe this is an error.', security=True)
    elif action == 'restore' and previous != 'approved':
        send_notice(student, 'Account access restored', 'An administrator has restored access to your CampusLoop account. If you did not expect this change, contact support.', security=True)
    flash(f'{student.username} status updated.', 'success')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/listing/<int:listing_id>/<action>', methods=['POST'])
@admin_required
def admin_listing_action(listing_id, action):
    listing = db.session.get(Listing, listing_id) or abort(404)
    title = listing.title
    seller = listing.seller
    if action == 'reject':
        if listing.status == 'rejected':
            flash('This listing is already rejected.', 'warning')
            return redirect(url_for('admin_dashboard'))
        if seller and seller.email:
            rejection_reason = request.form.get('reason', '').strip()
            reason_text = rejection_reason or 'The listing did not meet CampusLoop marketplace requirements.'
            send_notice(
                seller,
                'Listing rejected',
                f'Your CampusLoop listing â€œ{title}â€ was rejected and is no longer visible in the marketplace.\n\nReason: {reason_text}\n\nYou may delete the rejected listing from My Listings or contact the CampusLoop team if you need clarification.',
            )
        listing.status = 'rejected'
        db.session.commit()
        flash(f'Listing â€œ{title}â€ was rejected. The student was emailed.', 'success')
        return redirect(url_for('admin_dashboard'))

    if action == 'delete':
        permanently_delete_listing(listing)
        db.session.commit()
        flash(f'Listing â€œ{title}â€ was permanently deleted from the database.', 'success')
        return redirect(url_for('admin_dashboard'))

    abort(404)

@app.errorhandler(413)
def too_large(_):
    flash('The selected file is too large. The total request limit is 12 MB.', 'danger')
    return redirect(request.referrer or url_for('home'))

with app.app_context():
    # Safe startup initialization: create missing tables and add only missing columns.
    # Never drop, reset or replace production data.
    db.create_all()
    # Seed editable banner records from the bundled artwork on first startup only.
    if Banner.query.count() == 0:
        defaults = [
            ('Find your next tech upgrade', 'Discover phones, laptops and gadgets shared by students.', 'Electronics', 'electronics.webp'),
            ('Refresh your everyday style', 'Explore clothing, shoes and accessories around campus.', 'Fashion', 'fashion.webp'),
            ('Make campus life easier', 'Find useful home items and student essentials.', 'Home', 'home-essentials.webp'),
            ('Skills and services, nearby', 'Connect with students offering useful services.', 'Services', 'student-services.webp'),
        ]
        for index, (headline, description, category, filename) in enumerate(defaults, start=1):
            source = BASE_DIR / 'static' / 'marketplace-banners' / filename
            if source.exists():
                destination = BANNER_UPLOADS / filename
                if not destination.exists(): shutil.copy2(source, destination)
                db.session.add(Banner(headline=headline, description=description, category=category,
                                      image_name=filename, active=True, sort_order=index))
        db.session.commit()
    if SiteSetting.query.first() is None:
        db.session.add(SiteSetting())
        db.session.commit()
    inspector = inspect(db.engine)
    tables = set(inspector.get_table_names())

    def ensure_column(table, column, ddl):
        cols={c['name'] for c in inspect(db.engine).get_columns(table)} if table in inspect(db.engine).get_table_names() else set()
        if column not in cols:
            with db.engine.begin() as conn:
                conn.execute(db.text(f'ALTER TABLE {table} ADD COLUMN {column} {ddl}'))

    if 'student' in tables:
        ensure_column('student','profile_picture','VARCHAR(255)')
    if 'message' in tables:
        ensure_column('message','image_name','VARCHAR(255)')
    if 'notification' in tables:
        ensure_column('notification','popup_shown','BOOLEAN NOT NULL DEFAULT FALSE')
    if 'category' in tables:
        ensure_column('category','specifications','TEXT')
        ensure_column('category','buying_tips','TEXT')
    if 'listing' in tables:
        ensure_column('listing','location_id','INTEGER')
        ensure_column('listing','condition','VARCHAR(80)')
        ensure_column('listing','negotiable','BOOLEAN DEFAULT FALSE')
        ensure_column('listing','specifications','TEXT')
        ensure_column('listing','views','INTEGER DEFAULT 0')
        ensure_column('listing','created_at','TIMESTAMP DEFAULT CURRENT_TIMESTAMP')
        ensure_column('listing','new_until','TIMESTAMP')

    Student.query.filter(Student.status == 'pending').update({'status': 'approved'}, synchronize_session=False)
    # Legacy paid listings that were waiting for admin review are now live under the new flow.
    Listing.query.filter_by(status='pending').update({'status': 'approved'}, synchronize_session=False)
    db.session.commit()

    if Category.query.count() == 0:
        for n in ['Books & notes', 'Electronics', 'Clothing & shoes', 'Room essentials', 'Sports & hobbies', 'Other']:
            db.session.add(Category(name=n, specifications=specs_json(DEFAULT_CATEGORY_SPECS.get(n, DEFAULT_CATEGORY_SPECS['Other'])), buying_tips=json.dumps(DEFAULT_BUYING_TIPS.get(n, DEFAULT_BUYING_TIPS['Other']), ensure_ascii=False)))
        db.session.commit()
    else:
        for category in Category.query.all():
            if not category.specifications:
                category.specifications=specs_json(DEFAULT_CATEGORY_SPECS.get(category.name, DEFAULT_CATEGORY_SPECS['Other']))
            if not category.buying_tips:
                category.buying_tips=json.dumps(DEFAULT_BUYING_TIPS.get(category.name, DEFAULT_BUYING_TIPS['Other']), ensure_ascii=False)
        db.session.commit()

    if Location.query.count() == 0:
        db.session.add_all([Location(name=n) for n in DEFAULT_LOCATIONS]); db.session.commit()

if __name__ == '__main__': app.run(debug=True)
