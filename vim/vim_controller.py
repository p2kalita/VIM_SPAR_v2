from importlib.resources import files
import mimetypes
import os
import time
from pathlib import Path
from datetime import datetime
from vim.timezone import get_ist_now

from flask import app, render_template, redirect, request, url_for, flash, session, Response, jsonify, make_response
from werkzeug.security import check_password_hash, generate_password_hash
from yaml import load_all
from sqlalchemy.orm import joinedload

from vim_database.models import User, Vendor, ValidationResult, RejectedDocument, Approval, Invoice, InvoiceDocument
from vim_database.models import SystemConfiguration
from vim_database.database import db
from functools import wraps
from vim_logger import get_logger

# RBAC — central permission system
from vim.rbac import permission_required, Permission, has_permission

logger = get_logger("vim.controller")


def register_routes(app):

    # -----------------------------------------------------------------------
    # AUTH HELPERS
    # The decorators below are kept for backward-compatibility but now delegate
    # to the centralised RBAC system in vim/rbac.py.
    # New routes should use @permission_required(Permission.XYZ) directly.
    # -----------------------------------------------------------------------
    def login_required(view):
        """Ensure the user is authenticated (any role)."""
        @wraps(view)
        def wrapped(*args, **kwargs):
            if 'user_id' not in session:
                flash("Please log in to continue.", "warning")
                return redirect(url_for('login'))
            return view(*args, **kwargs)
        return wrapped

    def admin_required(view):
        """Shim: require any admin-level permission (USER_MANAGE is a proxy)."""
        return permission_required(Permission.USER_MANAGE)(view)

    def approver_required(view):
        """Shim: require invoice.approve permission."""
        return permission_required(Permission.INVOICE_APPROVE)(view)

    # ---------------- HOME ROUTE ----------------
    @app.route('/')
    def home():
        return render_template('home.html')

    # ---------------- USER HOME / VENDOR DASHBOARD (post-login) ----------------
    @app.route('/home/<int:user_id>')
    @login_required
    def user_home(user_id):
        # Prevent a user from viewing another user's dashboard
        if session['user_id'] != user_id:
            flash("You don't have access to that page.", "danger")
            return redirect(url_for('user_home', user_id=session['user_id']))

        # Fetch the vendor record this user belongs to (ABAC: own data only)
        vendor_id = session.get('vendor_id')
        vendor = Vendor.query.get(vendor_id) if vendor_id else None

        # Fetch invoices scoped to this vendor
        invoices = (
            Invoice.query
            .filter_by(VendorID=vendor_id)
            .order_by(Invoice.InvoiceID.desc())
            .limit(50)
            .all()
        ) if vendor_id else []

        # Summary counts for the stat cards
        total_count    = len(invoices)
        approved_count = sum(1 for i in invoices if 'approved' in (i.InvoiceStatus or '').lower())
        rejected_count = sum(1 for i in invoices if 'reject'   in (i.InvoiceStatus or '').lower())
        pending_count  = sum(1 for i in invoices if 'pending'  in (i.InvoiceStatus or '').lower())

        return render_template(
            'vendor_dashboard.html',
            user_id=user_id,
            vendor=vendor,
            invoices=invoices,
            total_count=total_count,
            approved_count=approved_count,
            rejected_count=rejected_count,
            pending_count=pending_count,
        )


    # ---------------- LOGIN ----------------
    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if request.method == 'POST':
            email = request.form.get('email')
            password = request.form.get('password')
            logger.info("[AUTH] Login attempt for email: %s", email)

            this_user = User.query.filter_by(Email=email).first()

            if this_user:
                if check_password_hash(this_user.PasswordHash, password):
                    session['user_id']   = this_user.UserID
                    session['role']      = this_user.Role
                    session['username']  = this_user.Username
                    session['vendor_id'] = this_user.VendorID   # RBAC: used for vendor data scoping
                    logger.info("[AUTH] Login successful: UserID=%s, Role=%s, Username='%s'",
                                this_user.UserID, this_user.Role, this_user.Username)
                    flash(f"Welcome back, {this_user.Username}!", "success")
                    if this_user.Role == 'admin':
                        return redirect(url_for('admin_activities'))
                    elif this_user.Role == 'approver':
                        return redirect(url_for('approver_approvals'))
                    else:
                        return redirect(url_for('user_home', user_id=this_user.UserID))
                else:
                    logger.warning("[AUTH] Password incorrect for email: %s", email)
                    flash("Incorrect password. Please try again.", "danger")
            else:
                logger.warning("[AUTH] User not found for email: %s", email)
                flash("User not found. Please register first.", "warning")

        return render_template('login.html')

    # ---------------- LOGOUT ----------------
    @app.route('/logout')
    def logout():
        user_id = session.get('user_id')
        logger.info("[AUTH] User logged out: UserID=%s", user_id)
        session.clear()
        flash("You've been logged out.", "success")
        return redirect(url_for('login'))

    # ---------------- REGISTER ----------------
    @app.route('/register', methods=['GET', 'POST'])
    def register():
        if request.method == 'POST':
            email = request.form.get('email')
            password = request.form.get('password')

            this_user = User.query.filter_by(Email=email).first()

            if this_user:
                flash("User already registered. Please login instead.", "warning")
                return redirect(url_for('login'))
            else:
                flash("Registration requires an admin-created vendor account. Please contact your administrator.", "warning")
                return redirect(url_for('login'))

        return render_template('registration.html')

    # ---------------- ADMIN ----------------
    @app.route('/admin', methods=['GET', 'POST'])
    @admin_required
    def admin_activities():
        return render_template('vim_admin_dashboard.html')

    @app.route('/admin/dashboard')
    @admin_required
    def admin_kpi_dashboard():
        from vim.dashboard.service import get_dashboard_metrics
        view = request.args.get("view", "all")
        vendor_id = request.args.get("vendor_id", type=int)
        approver = request.args.get("approver")
        metrics = get_dashboard_metrics(
            view=view,
            vendor_id=vendor_id,
            approver=approver,
        )
        return render_template('vim_admin_kpi_dashboard.html', metrics=metrics)

    @app.route('/admin/issues', methods=['GET', 'POST'])
    @admin_required
    def admin_vim_issues():
        return render_template('vim_admin_events_dashboard.html')

    @app.route('/admin/pipeline')
    @admin_required
    def admin_pipeline_monitor():
        from vim.pipeline_parser import parse_log
        pipeline_rows = parse_log()
        return render_template('vim_admin_pipeline.html', pipeline_rows=pipeline_rows)

    @app.route('/admin/users')
    @admin_required
    def admin_user_activities():

        users = User.query.order_by(User.UserID.desc()).all()

        vendors = Vendor.query.order_by(
            Vendor.VendorName
        ).all()

        return render_template(
            'vim_admin_users.html',
            users=users,
            vendors=vendors
        )

    @app.route('/admin/users/add', methods=['POST'])
    @admin_required
    def admin_add_user():

        try:

            user = User(
                Username=request.form['username'],
                Email=request.form['email'],
                PasswordHash=generate_password_hash(request.form['password']),
                Role=request.form['role'],
                VendorID=int(request.form['vendor_id']),
                IsActive=bool(
                    int(request.form['is_active'])
                )
            )

            db.session.add(user)
            db.session.commit()

            flash(
                "User created successfully.",
                "success"
            )

        except Exception as ex:

            db.session.rollback()

            flash(
                f"Error : {str(ex)}",
                "danger"
            )

        return redirect(
            url_for('admin_user_activities')
        )
        
    @app.route('/admin/users/toggle/<int:user_id>', methods=['POST'])
    @admin_required
    def admin_toggle_user(user_id):

        user = User.query.get_or_404(user_id)

        user.IsActive = not user.IsActive

        db.session.commit()

        flash(
            "User status updated.",
            "success"
        )

        return redirect(
            url_for('admin_user_activities')
        )
        
    @app.route('/admin/users/delete/<int:user_id>', methods=['POST'])
    @admin_required
    def admin_delete_user(user_id):

        user = User.query.get_or_404(user_id)

        try:
            db.session.delete(user)
            db.session.commit()
            flash(
                "User deleted successfully.",
                "success"
            )
        except Exception as ex:
            db.session.rollback()
            flash(f"Cannot delete user. {str(ex)}", "danger")

        return redirect(
            url_for('admin_user_activities')
        )
        
    @app.route(
        '/admin/users/edit/<int:user_id>',
        methods=['GET','POST']
    )
    @admin_required
    def admin_edit_user(user_id):

        user = User.query.get_or_404(user_id)

        vendors = Vendor.query.all()

        if request.method == 'POST':

            try:
                user.Username = request.form['username']
                user.Email = request.form['email']
                user.Role = request.form['role']
                user.VendorID = int(request.form['vendor_id'])  # Bug #7: cast to int

                db.session.commit()

                flash(
                    "User updated successfully.",
                    "success"
                )

                return redirect(
                    url_for('admin_user_activities')
                )

            except Exception as ex:
                db.session.rollback()
                flash(f"Error updating user: {str(ex)}", "danger")

        return render_template(
            'vim_admin_user_edit.html',
            user=user,
            vendors=vendors
        )

    # -----------added for approver-----------------
    @app.route('/admin/approval', methods=['GET', 'POST'])
    @admin_required
    def admin_approval():
 
        approvers = User.query.filter_by(
            Role='approver',
            IsActive=True
        ).all()
 
        if request.method == 'POST':

            raw_ids = request.form.getlist('invoice_id')
            approver_user_id = request.form.get('approver_user_id')

            invoice_ids = []
            for raw in raw_ids:
                try:
                    invoice_ids.append(int(raw))
                except (TypeError, ValueError):
                    continue
            invoice_ids = list(dict.fromkeys(invoice_ids))

            if not invoice_ids:
                flash("Select at least one invoice file.", "danger")
                return redirect(url_for('admin_approval'))

            approver = User.query.filter_by(
                UserID=approver_user_id,
                Role='approver',
                IsActive=True
            ).first()

            if not approver:
                flash("Selected user is not an active approver.", "danger")
                return redirect(url_for('admin_approval'))

            assigned = []
            skipped = []
            missing = []

            for invoice_id in invoice_ids:
                invoice = db.session.get(Invoice, invoice_id)
                if invoice is None:
                    missing.append(str(invoice_id))
                    continue

                existing_approval = Approval.query.filter_by(
                    InvoiceID=invoice.InvoiceID,
                    ApproverUserID=approver.UserID,
                    ApprovalStatus='Pending'
                ).first()
                if existing_approval:
                    skipped.append(
                        invoice.InvoiceNumber or f"Invoice {invoice.InvoiceID}"
                    )
                    continue

                db.session.add(Approval(
                    InvoiceID=invoice.InvoiceID,
                    ApproverUserID=approver.UserID,
                    ApprovalStatus='Pending',
                    ApprovalDate=get_ist_now()
                ))
                invoice.InvoiceStatus = "Pending Approval"
                assigned.append(
                    invoice.InvoiceNumber or f"Invoice {invoice.InvoiceID}"
                )

            if assigned:
                db.session.commit()
                flash(
                    f"Assigned {len(assigned)} file(s) to {approver.Username}: "
                    + ", ".join(assigned),
                    "success",
                )
            else:
                db.session.rollback()

            if skipped:
                flash(
                    "Already pending with this approver: " + ", ".join(skipped),
                    "warning",
                )
            if missing:
                flash(
                    "Invoice(s) not found: " + ", ".join(missing),
                    "danger",
                )

            return redirect(url_for('admin_approval'))
 
        file_by_invoice = {}
        for doc in InvoiceDocument.query.order_by(InvoiceDocument.DocumentID.asc()).all():
            file_by_invoice.setdefault(doc.InvoiceID, doc.FileName)

        invoices = (
            Invoice.query
            .options(joinedload(Invoice.vendor))
            .order_by(Invoice.InvoiceID.desc())
            .all()
        )
        invoice_choices = []
        for inv in invoices:
            file_name = file_by_invoice.get(inv.InvoiceID)
            if file_name:
                label = f"{file_name} — {inv.InvoiceNumber}"
            else:
                label = inv.InvoiceNumber or f"Invoice {inv.InvoiceID}"
            if inv.vendor and inv.vendor.VendorName:
                label = f"{label} ({inv.vendor.VendorName})"
            invoice_choices.append({"id": inv.InvoiceID, "label": label})
        logger.info("[APPROVAL] Assignable invoices: %s", len(invoice_choices))

        approvals = (
            Approval.query
            .options(
                joinedload(Approval.invoice).joinedload(Invoice.vendor),
                joinedload(Approval.user),
            )
            .order_by(Approval.ApprovalID.desc())
            .all()
        )
 
        return render_template(
            'vim_admin_approval.html',
            approvers=approvers,
            approvals=approvals,
            invoice_choices=invoice_choices,
        )
 
     # --------------------Added Approver Approval page----------------------------
    @app.route('/approver/approvals')
    @approver_required
    def approver_approvals():
 
        approver_user_id = session.get('user_id')
 
        approvals = (
            Approval.query
            .options(joinedload(Approval.invoice).joinedload(Invoice.vendor))
            .filter_by(
                ApproverUserID=approver_user_id,
                ApprovalStatus='Pending'
            )
            .order_by(Approval.ApprovalID.desc())
            .all()
        )
 
        return render_template(
            'vim_approver_approvals.html',
            approvals=approvals
        )

    @app.route('/approver/approvals/<int:approval_id>')
    @approver_required
    def approver_approval_detail(approval_id):
        approver_user_id = session.get('user_id')
        approval = (
            Approval.query
            .options(
                joinedload(Approval.invoice).joinedload(Invoice.vendor),
                joinedload(Approval.invoice).joinedload(Invoice.line_items),
            )
            .filter_by(
                ApprovalID=approval_id,
                ApproverUserID=approver_user_id,
            )
            .first_or_404()
        )
        return render_template(
            'vim_approver_approval_detail.html',
            approval=approval,
            invoice=approval.invoice,
        )

    @app.route('/approver/decision/<int:approval_id>', methods=['POST'])
    @approver_required
    def approver_decision(approval_id):
 
        approver_user_id = session.get('user_id')
 
        approval = Approval.query.filter_by(
            ApprovalID=approval_id,
            ApproverUserID=approver_user_id,
            ApprovalStatus='Pending'
        ).first_or_404()
 
        decision = request.form.get('decision')
 
        if decision not in ['Approved', 'Rejected']:
           flash("Invalid approval decision.", "danger")
           return redirect(url_for('approver_approvals'))

        comments = (request.form.get('comments') or '').strip()[:255]
        approval.ApprovalStatus = decision
        approval.ApprovalDate = get_ist_now()
        approval.Comments = comments or None

        invoice = db.session.get(Invoice, approval.InvoiceID)
        if invoice is not None:
            if decision == 'Rejected':
                invoice.InvoiceStatus = 'Rejected'
            else:
                other_pending = (
                    Approval.query.filter(
                        Approval.InvoiceID == invoice.InvoiceID,
                        Approval.ApprovalStatus == 'Pending',
                        Approval.ApprovalID != approval.ApprovalID,
                    ).count()
                )
                invoice.InvoiceStatus = (
                    'Pending Approval' if other_pending else 'Approved'
                )
 
        db.session.commit()
 
        flash(
             f"Invoice {decision.lower()} successfully.",
             "success"
        )
 
        return redirect(url_for('approver_approvals'))
        
    # -----------------VENDOR Management ------------------------
    
    @app.route('/admin/vendors')
    @admin_required
    def admin_vendor_activities():

        vendors = Vendor.query.order_by(
            Vendor.VendorID.desc()
        ).all()

        return render_template(
            'vim_admin_vendors.html',
            vendors=vendors
        )
    
    @app.route(
        '/admin/vendors/add',
        methods=['POST']
    )
    @admin_required
    def admin_add_vendor():

        try:

            vendor = Vendor(
                VendorName=request.form['vendor_name'],
                GSTNumber=request.form['gst_number'],
                Address=request.form['address'],
                Email=request.form['email'],
                PhoneNumber=request.form['phone'],
                Status=int(request.form['status'])
            )

            db.session.add(vendor)

            db.session.commit()

            flash(
                "Vendor added successfully.",
                "success"
            )

        except Exception as ex:

            db.session.rollback()

            flash(
                str(ex),
                "danger"
            )

        return redirect(
            url_for(
                'admin_vendor_activities'
            )
        )
    
    @app.route(
        '/admin/vendors/edit/<int:vendor_id>',
        methods=['GET', 'POST']
    )
    @admin_required
    def admin_edit_vendor(vendor_id):

        vendor = Vendor.query.get_or_404(
            vendor_id
        )

        if request.method == 'POST':

            from vim.extraction.due_date import MAX_TERM_DAYS, MIN_TERM_DAYS

            raw_term = (request.form.get('payment_term_days') or '').strip()
            term_days = None
            if raw_term:
                try:
                    term_days = int(raw_term)
                except ValueError:
                    term_days = -1
                if not MIN_TERM_DAYS <= term_days <= MAX_TERM_DAYS:
                    flash(
                        f"Payment term must be a whole number of days from "
                        f"{MIN_TERM_DAYS} to {MAX_TERM_DAYS}.",
                        "danger",
                    )
                    return render_template('vim_admin_vendor_edit.html', vendor=vendor)

            try:
                vendor.PaymentTermDays = term_days
                vendor.VendorName = request.form['vendor_name']
                vendor.GSTNumber = request.form['gst_number']
                vendor.Address = request.form['address']
                vendor.Email = request.form['email']
                vendor.PhoneNumber = request.form['phone']
                vendor.Status = int(
                    request.form['status']
                )

                db.session.commit()

                flash(
                    "Vendor updated successfully.",
                    "success"
                )

                return redirect(
                    url_for(
                        'admin_vendor_activities'
                    )
                )

            except Exception as ex:
                db.session.rollback()
                flash(f"Error updating vendor: {str(ex)}", "danger")

        return render_template(
            'vim_admin_vendor_edit.html',
            vendor=vendor
        )
        
    @app.route(
        '/admin/vendors/toggle/<int:vendor_id>',
        methods=['POST']
    )
    @admin_required
    def admin_toggle_vendor(vendor_id):

        vendor = Vendor.query.get_or_404(
            vendor_id
        )

        if vendor.Status == 1:
            vendor.Status = 0
        else:
            vendor.Status = 1

        db.session.commit()

        flash(
            "Vendor status updated.",
            "success"
        )

        return redirect(
            url_for(
                'admin_vendor_activities'
            )
        )
    
    @app.route(
        '/admin/vendors/delete/<int:vendor_id>',
        methods=['POST']
    )
    @admin_required
    def admin_delete_vendor(vendor_id):

        vendor = Vendor.query.get_or_404(
            vendor_id
        )

        try:

            db.session.delete(vendor)

            db.session.commit()

            flash(
                "Vendor deleted successfully.",
                "success"
            )

        except Exception as ex:

            db.session.rollback()

            flash(
                f"Cannot delete vendor. {str(ex)}",
                "danger"
            )

        return redirect(
            url_for(
                'admin_vendor_activities'
            )
        )
    
    # -----------------SYSTEM CONFIGURATION ---------------------
    @app.route(
        '/admin/settings',
        methods=['GET','POST']
    )
    @admin_required
    def admin_settings():

        config = SystemConfiguration.query.first()

        if not config:

            config = SystemConfiguration()

            db.session.add(config)

            db.session.commit()

        if request.method == 'POST':

            config.AppName = request.form[
                'app_name'
            ]

            config.Environment = request.form[
                'environment'
            ]

            config.Currency = request.form[
                'currency'
            ]

            config.LLMProvider = request.form[
                'llm_provider'
            ]

            config.ModelName = request.form[
                'model_name'
            ]

            config.Temperature = float(
                request.form['temperature']
            )

            config.OCRProvider = request.form[
                'ocr_provider'
            ]

            config.ConfidenceThreshold = float(
                request.form[
                    'confidence_threshold'
                ]
            )

            config.ApprovalLevels = int(
                request.form[
                    'approval_levels'
                ]
            )

            config.AutoApproveLimit = float(
                request.form[
                    'auto_approve_limit'
                ]
            )

            config.SMTPServer = request.form[
                'smtp_server'
            ]

            config.SMTPPort = int(
                request.form[
                    'smtp_port'
                ]
            )

            config.OpenAIKey = request.form[
                'openai_key'
            ]

            config.GeminiKey = request.form[
                'gemini_key'
            ]

            db.session.commit()

            flash(
                "Configuration updated successfully.",
                "success"
            )

        return render_template(
            "vim_admin_settings.html",
            config=config
        )

    # ---------------- GMAIL INBOX INGEST ----------------
    @app.route('/admin/gmail', methods=['GET', 'POST'])
    @admin_required
    def admin_gmail():
        from vim.gmail import service as gmail

        account = gmail.get_account()
        if request.method == 'POST':
            action = (request.form.get('action') or '').strip()
            if action == 'save':
                try:
                    poll = int(request.form.get('poll_seconds') or gmail.default_poll_seconds())
                except ValueError:
                    poll = gmail.default_poll_seconds()
                gmail.save_settings(
                    search_query=request.form.get('search_query'),
                    poll_seconds=poll,
                )
                flash("Gmail ingest settings saved.", "success")
            elif action == 'pause':
                gmail.set_enabled(False)
                flash("Gmail ingest paused. New mail will not be processed until you resume.", "info")
            elif action == 'resume':
                gmail.set_enabled(True)
                flash("Gmail ingest resumed. New invoice attachments will enter the extraction flow.", "success")
            elif action == 'ignore_old':
                gmail.ignore_mail_before_now()
                flash("Older inbox mail will be ignored. Only messages you send from now on are processed.", "success")
            elif action == 'disconnect':
                gmail.disconnect_account()
                flash("Gmail disconnected.", "success")
            elif action == 'sync':
                if not gmail.is_connected():
                    flash("Connect Gmail first.", "warning")
                else:
                    from flask import current_app
                    summary = gmail.sync_inbox(current_app._get_current_object())
                    ingested = summary.get("ingested") or 0
                    errors = summary.get("errors") or 0
                    detail = summary.get("detail")
                    if detail and ingested == 0 and errors == 0:
                        flash(detail, "info")
                    else:
                        flash(
                            f"Gmail sync checked {summary.get('checked', 0)} message(s): "
                            f"{ingested} sent to extraction, "
                            f"{summary.get('skipped', 0)} skipped, "
                            f"{errors} error(s).",
                            "success" if errors == 0 else "warning",
                        )
            return redirect(url_for('admin_gmail'))

        last_error = (account.LastError if account else None) or ""
        return render_template(
            'vim_admin_gmail.html',
            account=account,
            oauth_ok=gmail.oauth_configured(),
            redirect_uri=gmail.redirect_uri_from_request(),
            default_query=gmail.default_search_query(),
            messages=gmail.recent_messages(30),
            gmail_api_url=gmail.gmail_api_enable_url(),
            gmail_api_disabled="Gmail API is not enabled" in last_error
            or "has not been used" in last_error,
        )

    @app.route('/admin/gmail/connect')
    @admin_required
    def admin_gmail_connect():
        from vim.gmail import service as gmail

        if not gmail.oauth_configured():
            flash(
                "Add GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET to .env, "
                "then restart the server.",
                "warning",
            )
            return redirect(url_for('admin_gmail'))
        try:
            redirect_uri = gmail.redirect_uri_from_request()
            logger.info("[GMAIL] Starting OAuth with redirect_uri=%s", redirect_uri)
            url, state = gmail.build_authorize_url(redirect_uri)
            session['gmail_oauth_state'] = state
            session['gmail_oauth_redirect'] = redirect_uri
            return redirect(url)
        except Exception as e:
            logger.error("[GMAIL] Could not start OAuth: %s", e, exc_info=True)
            flash(f"Could not start Gmail connect: {e}", "danger")
            return redirect(url_for('admin_gmail'))

    @app.route('/admin/gmail/callback')
    @admin_required
    def admin_gmail_callback():
        from vim.gmail import service as gmail

        if request.args.get('error'):
            flash(f"Gmail access was not granted: {request.args.get('error')}", "danger")
            return redirect(url_for('admin_gmail'))
        if request.args.get('state') != session.get('gmail_oauth_state'):
            flash("Gmail connect failed (OAuth state mismatch). Try Connect Gmail again.", "danger")
            return redirect(url_for('admin_gmail'))
        redirect_uri = session.get('gmail_oauth_redirect') or gmail.redirect_uri_from_request()
        try:
            payload = gmail.exchange_code(redirect_uri, request.url)
            gmail.save_connection(
                payload["token_json"],
                payload.get("email") or "",
                user_id=session.get('user_id'),
            )
            session.pop('gmail_oauth_state', None)
            session.pop('gmail_oauth_redirect', None)
            flash(
                f"Connected {payload.get('email') or 'Gmail'}. "
                "New invoice attachments will be processed automatically.",
                "success",
            )
        except Exception as e:
            logger.error("[GMAIL] OAuth callback failed: %s", e, exc_info=True)
            flash(f"Could not finish Gmail connect: {e}", "danger")
        return redirect(url_for('admin_gmail'))

    # ---------------- OUTLOOK (MICROSOFT 365) INBOX INGEST ----------------
    @app.route('/admin/outlook', methods=['GET', 'POST'])
    @admin_required
    def admin_outlook():
        from vim.outlook import service as outlook

        account = outlook.get_account()
        if request.method == 'POST':
            action = (request.form.get('action') or '').strip()
            if action == 'save':
                folder_id = request.form.get('folder_id')
                folder_name = None
                if folder_id is not None:
                    names = dict(zip(request.form.getlist('folder_ids'),
                                     request.form.getlist('folder_names')))
                    folder_name = names.get(folder_id)
                try:
                    outlook.save_settings(
                        folder_id=folder_id,
                        folder_name=folder_name,
                        sender_filter=request.form.get('sender_filter'),
                        poll_seconds=request.form.get('poll_seconds'),
                    )
                    flash("Outlook ingest settings saved.", "success")
                except ValueError as e:
                    flash(str(e), "danger")
            elif action == 'pause':
                outlook.set_enabled(False)
                flash("Outlook ingest paused. New mail will not be processed until you resume.", "info")
            elif action == 'resume':
                outlook.set_enabled(True)
                flash("Outlook ingest resumed. New invoice attachments will enter the extraction flow.", "success")
            elif action == 'ignore_old':
                outlook.ignore_mail_before_now()
                flash("Mail already in the mailbox will be ignored. Only mail arriving from now on is processed.", "success")
            elif action == 'disconnect':
                outlook.disconnect_account()
                flash("Outlook disconnected.", "success")
            elif action == 'sync':
                if not outlook.is_connected():
                    flash("Connect Outlook first.", "warning")
                else:
                    from flask import current_app
                    summary = outlook.sync_inbox(current_app._get_current_object())
                    ingested = summary.get("ingested") or 0
                    errors = summary.get("errors") or 0
                    detail = summary.get("detail")
                    if detail and ingested == 0:
                        flash(detail, "info" if errors == 0 else "warning")
                    else:
                        flash(
                            f"Outlook sync checked {summary.get('checked', 0)} message(s): "
                            f"{ingested} sent to extraction, "
                            f"{summary.get('skipped', 0)} skipped, "
                            f"{errors} error(s).",
                            "success" if errors == 0 else "warning",
                        )
            return redirect(url_for('admin_outlook'))

        state = outlook.connection_state(account)
        folders, folder_error = [], None
        if state in (outlook.STATE_CONNECTED, outlook.STATE_PAUSED):
            try:
                folders = outlook.list_folders(account)
            except Exception as e:
                folder_error = outlook.friendly_sync_error(e)
        return render_template(
            'vim_admin_outlook.html',
            account=account,
            state=state,
            missing=outlook.missing_settings(),
            redirect_uri=outlook.redirect_uri_from_request(),
            folders=folders,
            folder_error=folder_error,
            senders=(account.SenderFilter or "") if account else "",
            messages=outlook.recent_messages(30),
        )

    @app.route('/admin/outlook/connect')
    @admin_required
    def admin_outlook_connect():
        from vim.outlook import service as outlook

        missing = outlook.missing_settings()
        if missing:
            flash(f"Add {', '.join(missing)} to .env, then restart the server.", "warning")
            return redirect(url_for('admin_outlook'))
        try:
            redirect_uri = outlook.redirect_uri_from_request()
            logger.info("[OUTLOOK] Starting sign-in with redirect_uri=%s", redirect_uri)
            flow = outlook.build_auth_flow(redirect_uri)
            # The cookie session is small: keep only what the callback needs.
            session['outlook_auth_flow'] = {k: v for k, v in flow.items() if k != 'auth_uri'}
            return redirect(flow['auth_uri'])
        except Exception as e:
            logger.error("[OUTLOOK] Could not start sign-in: %s", e, exc_info=True)
            flash(f"Could not start Outlook connect: {e}", "danger")
            return redirect(url_for('admin_outlook'))

    @app.route('/admin/outlook/callback')
    @admin_required
    def admin_outlook_callback():
        from vim.outlook import service as outlook

        flow = session.pop('outlook_auth_flow', None)
        try:
            payload = outlook.complete_auth_flow(flow, request.args.to_dict())
            _, resumed = outlook.save_connection(
                payload["token_json"],
                payload.get("email") or "",
                user_id=session.get('user_id'),
            )
            if resumed:
                flash(
                    f"Reconnected {payload.get('email') or 'Outlook'}. Mail that arrived "
                    "while it was disconnected will be processed on the next check.",
                    "success",
                )
            else:
                flash(
                    f"Connected {payload.get('email') or 'Outlook'}. "
                    "New invoice attachments will be processed automatically.",
                    "success",
                )
        except outlook.OutlookConnectError as e:
            logger.warning("[OUTLOOK] Sign-in not completed: %s", e)
            flash(f"Outlook was not connected: {e}", "danger")
        except Exception as e:
            logger.error("[OUTLOOK] Sign-in callback failed: %s", e, exc_info=True)
            flash(f"Could not finish Outlook connect: {e}", "danger")
        return redirect(url_for('admin_outlook'))

    # ---------------- BACKGROUND ACTIVITY (polled by the activity window) ----------------
    @app.route('/admin/activity', methods=['GET'])
    def admin_activity():
        # Not admin_required: that leaves a flash message on every refused poll.
        if 'user_id' not in session or not has_permission(session.get('role', ''), Permission.USER_MANAGE):
            return jsonify({"error": "forbidden"}), 403
        from vim.extraction.activity import current_items

        response = jsonify({"items": current_items()})
        response.headers['Cache-Control'] = 'no-store'
        return response

    # ---------------- ONEDRIVE FOLDER INGEST ----------------
    @app.route('/admin/onedrive', methods=['GET', 'POST'])
    @admin_required
    def admin_onedrive():
        from vim.onedrive import service as onedrive

        if request.method == 'POST':
            from flask import current_app
            result = onedrive.check_folder(current_app._get_current_object())
            if result["error"]:
                flash(result["error"], "warning")
            else:
                flash(
                    f"Checked the folder: {result['ingested']} sent to extraction, "
                    f"{result['skipped']} skipped, {len(result['waiting'])} waiting.",
                    "success",
                )
            return redirect(url_for('admin_onedrive'))

        folder = onedrive.configured_folder()
        return render_template(
            'vim_admin_onedrive.html',
            folder=folder,
            folder_ok=bool(folder and folder.is_dir()),
            poll_seconds=onedrive.poll_seconds(),
            last=onedrive.last_check(),
            files=onedrive.recent_files(),
        )

#     # ---------------- INTELLIGENT INVOICE UPLOAD ----------------
#     @app.route('/admin/invoice_upload', methods=['GET', 'POST'])
#     @admin_required
#     def admin_invoice_upload():
#         from flask import current_app
#         from vim.extraction import config as extraction_config

#         results = []

#         # Read directly from ..env file (avoids stale app.config from wrong server instance)
#         llama_key, groq_key = extraction_config._read_keys()
#         current_app.config["LLAMA_CLOUD_API_KEY"] = llama_key
#         current_app.config["GROQ_API_KEY"] = groq_key
#         extraction_config.LLAMA_CLOUD_API_KEY = llama_key
#         extraction_config.GROQ_API_KEY = groq_key
#         keys_ok = bool(llama_key and groq_key)

#         if request.method == 'POST' and keys_ok:
#             files = request.files.getlist('invoice_files')
#             if not files or all(not f.filename for f in files):
#                 flash("Please select at least one invoice file.", "warning")
#                 return redirect(url_for('admin_invoice_upload'))

#             from vim.extraction.service import process_uploaded_file

#             processed_count = 0
#             processed_invoice_ids = []
#             total_files = sum(1 for f in files if f.filename)
#             logger.info("[UPLOAD ROUTE] Received %d file(s) for processing", total_files)

#             for f in files:
#                 if not f.filename:
#                     continue

#                 logger.info("[UPLOAD ROUTE] Processing file: '%s'", f.filename)
#                 try:
#                     record = process_uploaded_file(f)
#                     results.append(record)
#                     invoice_id = record.get("invoice_id")
#                     if record.get("invoice_id") is not None:
#                         processed_count += 1
#                         processed_invoice_ids.append(int(invoice_id))
#                     logger.info(
#                         "[UPLOAD ROUTE] '%s' → status=%s  invoice_id=%s",
#                         f.filename, record.get("status"), record.get("invoice_id")
#                     )

#                 except ValueError as e:
#                     logger.warning("[UPLOAD ROUTE] ValueError for '%s': %s", f.filename, e)
#                     flash(str(e), "danger")

#                 except OSError as e:
#                     logger.error("[UPLOAD ROUTE] OSError for '%s': %s", f.filename, e)
#                     flash(str(e).strip(), "danger")
#                     break
#                 except Exception as e:
#                     logger.exception("[UPLOAD ROUTE] Unexpected error for '%s'", f.filename)
#                     flash(f"Failed to process {f.filename}: {e}","danger")

# # --------------------------------------------------
# # STORE CURRENT UPLOAD IN SESSION
# # --------------------------------------------------
#             if processed_invoice_ids:
#                 session["current_invoice_ids"] = processed_invoice_ids
#                 session.modified = True
#                 logger.info(
#                     "[UPLOAD ROUTE] Stored %d invoice ID(s) in session: %s",
#                     len(processed_invoice_ids), processed_invoice_ids
#                 )

# # --------------------------------------------------
# # RUN VALIDATION AFTER ALL UPLOADS ARE PROCESSED
# # --------------------------------------------------

#             if processed_count:
#                 try:
#                     from vim.validation_setup.validation.run_validation import (
#                         run_validation)

#                     logger.info(
#                         "[UPLOAD ROUTE] Triggering validation for %d invoice(s): %s",
#                         len(processed_invoice_ids), processed_invoice_ids
#                     )
#                     validation_ok = run_validation(
#                         invoice_ids=processed_invoice_ids or None
#                     )

#                     if validation_ok:
#                         flash(
#                             f"Successfully extracted and validated "
#                             f"{processed_count} invoice(s).", "success")
#                     else:
#                         flash(
#                             f"{processed_count} invoice(s) extracted. "
#                             "Validation completed with warnings — check the event browser.",
#                             "warning")

#                 except Exception as e:
#                     logger.exception("[UPLOAD ROUTE] Validation crashed: %s", e)
#                     flash(f"Invoices were extracted, but validation failed: {e}", "danger")

#         elif request.method == 'POST' and not keys_ok:
#             flash(
#                 "API keys not loaded. Save .env in the project root and restart the server.",
#                 "danger",
#             )

#         return render_template('invoice_upload.html', results=results, keys_ok=keys_ok)

#     # ---------------- INVOICE DATA EXTRACTION REVIEW ----------------
#     @app.route('/admin/invoice_extraction', methods=['GET'])
#     @admin_required
#     def admin_invoice_extraction():
#         from vim.extraction.json_store import load_all, ENRICHED_PATH

#         records = load_all()
#         rows = []
#         for i, rec in enumerate(reversed(records)):
#             rows.append({
#                 "index": len(records) - 1 - i,
#                 "file_name": rec.get("file_name") or rec.get("stored_file_name") or "—",
#                 "vendor_name": rec.get("vendor_name") or "—",
#                 "invoice_number": rec.get("invoice_number") or "—",
#                 "invoice_date": rec.get("invoice_date") or "—",
#                 "amount": rec.get("total_due") or "—",
#                 "currency": rec.get("currency") or "",
#                 "status": "Failed" if rec.get("_extraction_error") else (
#                     "NeedsReview" if rec.get("_validation_issues") else "Success"
#                 ),
#                 "line_item_count": len(rec.get("line_items") or []),
#             })

#         return render_template(
#             'invoice_extraction.html',
#             extractions=rows,
#             json_path=str(ENRICHED_PATH),
#         )

#     @app.route('/admin/invoice_extraction/<int:record_index>', methods=['GET'])
#     @admin_required
#     def admin_invoice_extraction_detail(record_index):
#         import json
#         from vim.extraction.json_store import load_all

#         records = load_all()
#         if record_index < 0 or record_index >= len(records):
#             flash("Extraction record not found.", "warning")
#             return redirect(url_for('admin_invoice_extraction'))

#         record = records[record_index]
#         return render_template(
#             'invoice_extraction_detail.html',
#             record=record,
#             record_index=record_index,
#             record_json=json.dumps(record, indent=2, default=str),
#         )

#     @app.route('/admin/invoice_extraction/download', methods=['GET'])
#     @admin_required
#     def admin_invoice_extraction_download():
#         from flask import send_file
#         from vim.extraction.json_store import ENRICHED_PATH, load_all, save_all

#         if not ENRICHED_PATH.exists():
#             save_all(load_all())
#         if not ENRICHED_PATH.exists():
#             flash("No extractions yet. Upload an invoice first.", "warning")
#             return redirect(url_for('admin_invoice_upload'))

#         return send_file(ENRICHED_PATH, as_attachment=True, download_name="enriched.json")

    # ---------------- INTELLIGENT INVOICE UPLOAD ----------------
    @app.route('/admin/invoice_upload', methods=['GET', 'POST'])
    @permission_required(Permission.INVOICE_UPLOAD)
    def admin_invoice_upload():
        from flask import current_app
        from vim.extraction import config as extraction_config

        results = []

        # Read directly from ..env file (avoids stale app.config from wrong server instance)
        llama_key, groq_key = extraction_config._read_keys()
        current_app.config["LLAMA_CLOUD_API_KEY"] = llama_key
        current_app.config["GROQ_API_KEY"] = groq_key
        extraction_config.LLAMA_CLOUD_API_KEY = llama_key
        extraction_config.GROQ_API_KEY = groq_key
        keys_ok = bool(llama_key and groq_key)

        if request.method == 'POST' and keys_ok:
            files = request.files.getlist('invoice_files')
            logger.info("[UPLOAD] User %s posted %d file(s)", session.get('user_id'), len(files))
            if not files or all(not f.filename for f in files):
                logger.warning("[UPLOAD] No valid files in upload request")
                flash("Please select at least one invoice file.", "warning")
                return redirect(url_for('admin_invoice_upload'))

            from vim.extraction import jobs
            from vim.extraction.service import stage_upload

# --------------------------------------------------
# SAVE THE FILES, THEN EXTRACT IN THE BACKGROUND
#
# Extraction waits on three external APIs per document, so doing it inside
# this request left the browser on a blank page for the whole batch. The
# request now only stores the bytes and redirects to a progress page.
# --------------------------------------------------
            staged = []
            for f in files:
                if not f.filename:
                    continue
                try:
                    saved_path, orig_name = stage_upload(f)
                    staged.append((saved_path, orig_name))
                    logger.debug("[UPLOAD] Staged file '%s' -> %s", orig_name, saved_path)
                except ValueError as e:
                    logger.warning("[UPLOAD] Validation error for '%s': %s", f.filename, e)
                    flash(str(e), "warning")
                except OSError as e:
                    logger.error("[UPLOAD] OS error saving '%s': %s", f.filename, e)
                    flash(str(e).strip(), "danger")
                    break
                except Exception as e:
                    logger.error("[UPLOAD] Failed to save '%s': %s", f.filename, e, exc_info=True)
                    flash(f"Could not save {f.filename}: {e}", "danger")

            if not staged:
                logger.warning("[UPLOAD] No files staged successfully")
                return redirect(url_for('admin_invoice_upload'))

            from vim.extraction.receipts import SOURCE_UPLOAD, record_receipts

            record_receipts([p for p, _ in staged], source=SOURCE_UPLOAD)
            job_id = jobs.create_job(staged)
            logger.info("[UPLOAD] Created extraction job '%s' for %d staged file(s)", job_id, len(staged))
            jobs.start_job(current_app._get_current_object(), job_id, staged)

            return redirect(url_for('admin_invoice_upload_progress', job_id=job_id))

        elif request.method == 'POST' and not keys_ok:
            logger.error("[UPLOAD] Upload attempted but API keys are not loaded")
            flash(
                "API keys not loaded. Save .env in the project root and restart the server.",
                "danger",
            )

        return render_template(
            'invoice_upload.html',
            results=results,
            keys_ok=keys_ok,
            gemini_ok=bool(extraction_config.read_gemini_key()),
            gemini_model=extraction_config.GEMINI_MODEL,
            pending_not_invoice=[],
            pending_new_vendor=_pending_new_vendors(),
        )

    @app.route('/admin/invoice_upload/progress/<job_id>', methods=['GET'])
    @permission_required(Permission.INVOICE_UPLOAD)
    def admin_invoice_upload_progress(job_id):
        """Progress page for a background upload job; polls the status endpoint."""
        from vim.extraction import jobs

        job = jobs.get_job(job_id)
        if not job:
            flash("That upload has expired. Please upload again.", "warning")
            return redirect(url_for('admin_invoice_upload'))

        if job["status"] != "complete":
            return render_template('invoice_upload_progress.html', job=job)

        # Finished: apply the same session and flash handling the synchronous
        # version used to do, then show the results.
        results = job["results"]

        if job.get("invoice_ids"):
            session["current_invoice_ids"] = job["invoice_ids"]
            session.modified = True

        if job.get("validation_error"):
            flash(
                f"Invoices were extracted, but validation failed: "
                f"{job['validation_error']}",
                "danger",
            )
        elif job.get("invoice_ids"):
            elapsed = job.get("elapsed_seconds")
            timing = f" in {elapsed}s" if elapsed is not None else ""
            flash(
                f"Successfully extracted and validated "
                f"{len(job['invoice_ids'])} invoice(s){timing}.",
                "success",
            )

        for entry in job["files"]:
            if entry["status"] in ("error", "extraction_failed", "db_error"):
                flash(
                    f"{entry['file_name']}: {entry.get('detail') or entry['status']}",
                    "danger",
                )

        incomplete = [
            r for r in results if r.get("status") == "incomplete_header"
        ]
        if incomplete:
            flash(
                f"{len(incomplete)} document(s) held because the vendor name "
                "could not be read. Nothing was saved as an invoice — review "
                "them under Rejected Documents.",
                "warning",
            )

        _flash_vendor_registrations(results)
        _flash_not_invoices(results)
        _remember_pending_new_vendor(results)

        from vim.extraction import config as extraction_config

        return render_template(
            'invoice_upload.html',
            results=results,
            keys_ok=True,
            gemini_ok=bool(extraction_config.read_gemini_key()),
            gemini_model=extraction_config.GEMINI_MODEL,
            pending_not_invoice=[],
            elapsed_seconds=job.get("elapsed_seconds"),
            pending_new_vendor=_pending_new_vendors(),
        )

    @app.route('/admin/invoice_upload/status/<job_id>', methods=['GET'])
    @permission_required(Permission.INVOICE_UPLOAD)
    def admin_invoice_upload_status(job_id):
        """JSON status polled by the progress page."""
        from flask import jsonify
        from vim.extraction import jobs

        job = jobs.get_job(job_id)
        if not job:
            return jsonify({"status": "expired"}), 404

        # The progress page polls this endpoint; stamp the batch IDs onto
        # the session here so Invoice Validation is populated even if the
        # user leaves the progress screen before the final redirect.
        if job["status"] == "complete" and job.get("invoice_ids"):
            session["current_invoice_ids"] = list(job["invoice_ids"])
            session.modified = True

        elapsed = round(time.time() - job["created_at"], 1)
        return jsonify({
            "status": job["status"],
            "total": job["total"],
            "finished": job["finished"],
            "elapsed_seconds": job.get("elapsed_seconds") if job["status"] == "complete" else elapsed,
            "created_at": job.get("created_at"),
            "files": [
                {
                    "file_name": f["file_name"],
                    "status": f["status"],
                    "detail": f.get("detail"),
                    "elapsed_seconds": f.get("elapsed_seconds"),
                }
                for f in job["files"]
            ],
        })

    def _flash_vendor_registrations(records):
        """Tell the admin which vendors the upload added to the register."""
        created = []
        reactivated = []
        for r in records:
            name = r.get("vendor_name")
            if not name or r.get("invoice_id") is None:
                continue
            if r.get("_vendor_action") == "created":
                created.append(name)
            elif r.get("_vendor_action") == "reactivated":
                reactivated.append(name)

        if created:
            flash(
                "Registered new vendor(s) from the uploaded invoice(s): "
                f"{', '.join(sorted(set(created)))}. "
                "Review their GST number and contact details under Admin → Vendors.",
                "info",
            )
        if reactivated:
            flash(
                "Reactivated inactive vendor(s) found on the uploaded invoice(s): "
                f"{', '.join(sorted(set(reactivated)))}.",
                "info",
            )

    def _flash_not_invoices(records):
        """Empty/irrelevant files are auto-rejected; other non-invoices stay for review."""
        auto = [
            r for r in records
            if r.get("status") in ("empty", "irrelevant") or r.get("_auto_rejected")
        ]
        held = [
            r for r in records
            if r.get("status") == "not_invoice" and r not in auto
        ]
        if auto:
            names = ", ".join(
                (r.get("file_name") or "document") for r in auto
            )
            flash(
                f"{len(auto)} file(s) were empty or unrelated to invoices ({names}). "
                "They were rejected automatically and do not need review.",
                "info",
            )
        if not held:
            return
        names = ", ".join(
            (r.get("file_name") or "document") for r in held
        )
        flash(
            f"{len(held)} file(s) were not recognised as invoices ({names}). "
            "They were moved to Rejected Documents. Vendor matching was skipped.",
            "warning",
        )

    def _remember_pending_new_vendor(records):
        """Queue unknown-vendor invoices for an explicit register-or-stop decision."""
        incoming = [
            {
                "file_name": r.get("file_name"),
                "stored_file_name": r.get("stored_file_name"),
                "vendor_name": r.get("vendor_name"),
                "invoice_number": r.get("invoice_number"),
                "total_due": r.get("total_due"),
                "currency": r.get("currency"),
            }
            for r in records
            if r.get("status") == "vendor_not_registered" and r.get("stored_file_name")
        ]
        if not incoming:
            return

        existing = {
            p.get("stored_file_name"): p
            for p in (session.get("pending_new_vendor") or [])
            if p.get("stored_file_name")
        }
        for item in incoming:
            existing[item["stored_file_name"]] = item
        session["pending_new_vendor"] = list(existing.values())
        session.modified = True
        flash(
            f"{len(incoming)} invoice(s) extracted from a vendor that is not "
            "registered. Choose whether to register them or stop.",
            "warning",
        )

    def _pending_new_vendors():
        """Queued unknown-vendor invoices plus details from enriched.json."""
        from vim.extraction.json_store import find_by_stored_name

        items = []
        for p in session.get("pending_new_vendor") or []:
            rec = find_by_stored_name(p.get("stored_file_name")) or {}
            items.append({
                **p,
                "vendor_name": rec.get("vendor_name") or p.get("vendor_name"),
                "vendor_gst_number": rec.get("vendor_gst_number"),
                "vendor_vat_number": rec.get("vendor_vat_number"),
                "vendor_address": rec.get("vendor_address"),
                "vendor_email": rec.get("vendor_email"),
                "vendor_phone_number": rec.get("vendor_phone_number"),
                "vendor_code": rec.get("vendor_code"),
                "invoice_number": rec.get("invoice_number") or p.get("invoice_number"),
                "invoice_date": rec.get("invoice_date"),
                "total_due": rec.get("total_due") if rec.get("total_due") is not None else p.get("total_due"),
                "currency": rec.get("currency") or p.get("currency"),
            })
        return items

    # Document text lives in enriched.json, not the session — the session is a
    # signed cookie and would overflow its ~4KB limit.
    PENDING_PREVIEW_CHARS = 4000

    def _pending_record_text(file_name, stored_file_name):
        """Fetch the parsed text of a queued document from enriched.json."""
        from vim.extraction.json_store import load_all

        for rec in load_all():
            key = rec.get("file_name") or rec.get("stored_file_name")
            if key and key in (file_name, stored_file_name):
                return (rec.get("raw_text") or "").strip()
        return ""

    def _pending_with_content():
        """Queued documents plus a preview of what the classifier read."""
        from vim.extraction import config as extraction_config

        items = []
        for p in session.get('pending_not_invoice') or []:
            text = _pending_record_text(
                p.get("file_name"), p.get("stored_file_name")
            )
            suffix = Path(p.get("stored_file_name") or "").suffix.lower()
            items.append({
                **p,
                "is_image": suffix in extraction_config.IMAGE_EXTENSIONS,
                "preview": text[:PENDING_PREVIEW_CHARS],
                "preview_truncated": len(text) > PENDING_PREVIEW_CHARS,
                "char_count": len(text),
            })
        return items

    # ---------------- IMAGE PREVIEW OF A QUEUED DOCUMENT ----------------
    @app.route('/admin/invoice_upload/pending_image')
    @permission_required(Permission.INVOICE_UPLOAD)
    def admin_invoice_upload_pending_image():
        from vim.extraction.service import resolve_pending_upload

        stored_name = request.args.get('stored_file_name')

        queued = any(
            p.get('stored_file_name') == stored_name
            for p in (session.get('pending_not_invoice') or [])
        )
        if not queued:
            return Response("Not awaiting a decision.", status=404,
                            mimetype='text/plain')

        path = resolve_pending_upload(stored_name)
        if path is None or path.suffix.lower() not in (
            '.png', '.jpg', '.jpeg', '.webp', '.bmp', '.tiff', '.tif'
        ):
            return Response("No image available.", status=404,
                            mimetype='text/plain')

        # Served from memory rather than send_file: Windows keeps a handle on
        # the open file, which can block deleting it on "Stop & discard".
        mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        return Response(path.read_bytes(), mimetype=mime)

    # ---------------- FULL TEXT OF A QUEUED DOCUMENT ----------------
    @app.route('/admin/invoice_upload/pending_text')
    @permission_required(Permission.INVOICE_UPLOAD)
    def admin_invoice_upload_pending_text():
        stored_name = request.args.get('stored_file_name')

        entry = next(
            (
                p for p in (session.get('pending_not_invoice') or [])
                if p.get('stored_file_name') == stored_name
            ),
            None,
        )
        if entry is None:
            return Response(
                "That upload is no longer awaiting a decision.",
                status=404,
                mimetype='text/plain',
            )

        text = _pending_record_text(
            entry.get('file_name'), entry.get('stored_file_name')
        )
        header = f"--- {entry.get('file_name')} - text read by the AI check ---\n\n"
        return Response(
            header + (text or "(no text was extracted from this document)"),
            content_type='text/plain; charset=utf-8',
        )

    # ---------------- NOT-AN-INVOICE DECISION ----------------
    @app.route('/admin/invoice_upload/decide', methods=['POST'])
    @permission_required(Permission.INVOICE_UPLOAD)
    def admin_invoice_upload_decide():
        from vim.extraction.service import (
            discard_pending_upload,
            resolve_pending_upload,
        )

        action = request.form.get('action')
        stored_name = request.form.get('stored_file_name')

        pending = session.get('pending_not_invoice') or []
        entry = next(
            (p for p in pending if p.get('stored_file_name') == stored_name),
            None,
        )

        # Only files this session flagged are actionable, so a forged
        # stored_file_name cannot be pushed through the pipeline.
        if entry is None:
            flash("That upload is no longer awaiting a decision.", "warning")
            return redirect(url_for('admin_invoice_upload'))

        original_name = entry.get('file_name') or stored_name

        if action == 'stop':
            discard_pending_upload(
                stored_name, original_name, user_id=session.get("user_id")
            )
            flash(
                f"Stopped '{original_name}'. It was kept in Rejected Documents "
                "for later review and was not saved as an invoice.",
                "info",
            )

        elif action == 'proceed':
            saved_path = resolve_pending_upload(stored_name)
            if saved_path is None:
                flash(
                    f"'{original_name}' is no longer available on disk. "
                    "Please upload it again.",
                    "danger",
                )
            else:
                _force_process(
                    saved_path,
                    original_name,
                    register_new_vendor=bool(entry.get("vendor_approved")),
                )

        else:
            flash("Unknown action.", "warning")

        session['pending_not_invoice'] = [
            p for p in pending if p.get('stored_file_name') != stored_name
        ]
        session.modified = True

        return redirect(url_for('admin_invoice_upload'))

    @app.route('/admin/invoice_upload/vendor_decide', methods=['POST'])
    @permission_required(Permission.INVOICE_UPLOAD)
    def admin_invoice_upload_vendor_decide():
        from vim.extraction.service import (
            discard_pending_upload,
            persist_approved_vendor,
        )

        action = request.form.get('action')
        stored_name = request.form.get('stored_file_name')
        logger.info("[VENDOR-DECIDE] User=%s action='%s' for stored_file='%s'",
                    session.get('user_id'), action, stored_name)

        pending = session.get('pending_new_vendor') or []
        entry = next(
            (p for p in pending if p.get('stored_file_name') == stored_name),
            None,
        )
        if entry is None:
            logger.warning("[VENDOR-DECIDE] Upload '%s' not found in pending session list", stored_name)
            flash("That upload is no longer awaiting a vendor decision.", "warning")
            return redirect(url_for('admin_invoice_upload'))

        # It may have been resolved from its Rejected Documents page meanwhile.
        from vim.extraction.resolve import is_open
        held = RejectedDocument.query.filter_by(StoredFileName=stored_name).first()
        if held is not None and not is_open(held):
            session['pending_new_vendor'] = [
                p for p in pending if p.get('stored_file_name') != stored_name
            ]
            flash("That document has already been decided.", "warning")
            return redirect(url_for('admin_invoice_upload'))

        original_name = entry.get('file_name') or stored_name
        vendor_name = entry.get('vendor_name') or 'this vendor'

        if action == 'stop':
            logger.info("[VENDOR-DECIDE] Stopping upload '%s' for vendor '%s'", original_name, vendor_name)
            discard_pending_upload(
                stored_name, original_name, user_id=session.get("user_id")
            )
            flash(
                f"Stopped '{original_name}'. {vendor_name} was not registered. "
                "The document was kept in Rejected Documents for later review.",
                "info",
            )

        elif action == 'proceed':
            logger.info("[VENDOR-DECIDE] Proceeding with registration for vendor '%s' (file='%s')",
                        vendor_name, original_name)
            try:
                record = persist_approved_vendor(
                    stored_name,
                    original_name,
                    user_id=session.get("user_id"),
                    skip_invoice_check=True,
                )
            except Exception as e:
                logger.error("[VENDOR-DECIDE] Failed to persist vendor '%s': %s", vendor_name, e, exc_info=True)
                flash(f"Could not register {vendor_name}: {e}", "danger")
                return redirect(url_for('admin_invoice_upload'))

            invoice_id = record.get("invoice_id")
            if record.get("status") == "not_invoice":
                logger.info(
                    "[VENDOR-DECIDE] Vendor '%s' approved but '%s' is not an invoice",
                    vendor_name, original_name,
                )
                flash(
                    f"'{original_name}' is not an invoice, so '{vendor_name}' "
                    "was not registered. The file was moved to Rejected Documents.",
                    "warning",
                )
            elif invoice_id is None:
                logger.warning("[VENDOR-DECIDE] Registered '%s' but invoice was not saved: %s",
                               vendor_name, record.get('_db_error') or record.get('status'))
                flash(
                    f"Registered '{vendor_name}' but the invoice was not saved: "
                    f"{record.get('_db_error') or record.get('status')}",
                    "warning",
                )
            else:
                session["current_invoice_ids"] = [int(invoice_id)]
                session.modified = True
                try:
                    from vim.validation_setup.validation.run_validation import (
                        run_validation,
                    )
                    logger.info("[VENDOR-DECIDE] Triggering validation for new invoice_id=%s", invoice_id)
                    run_validation(invoice_ids=[int(invoice_id)])
                    flash(
                        f"Registered '{vendor_name}' and saved invoice "
                        f"{record.get('invoice_number') or invoice_id}.",
                        "success",
                    )
                except Exception as e:
                    logger.error("[VENDOR-DECIDE] Validation failed for invoice_id=%s: %s", invoice_id, e, exc_info=True)
                    flash(
                        f"Registered '{vendor_name}' and saved the invoice, "
                        f"but validation failed: {e}",
                        "danger",
                    )
        else:
            logger.warning("[VENDOR-DECIDE] Unknown action '%s'", action)
            flash("Unknown action.", "warning")

        session['pending_new_vendor'] = [
            p for p in pending if p.get('stored_file_name') != stored_name
        ]
        session.modified = True
        return redirect(url_for('admin_invoice_upload'))

    def _force_process(saved_path, original_name, *, register_new_vendor=False):
        """Run the pipeline on a rejected document the user chose to keep."""
        from vim.extraction.service import persist_approved_vendor, process_saved_file

        logger.info(
            "[FORCE-PROCESS] Forcing pipeline on '%s' (%s) register_vendor=%s",
            original_name, saved_path, register_new_vendor,
        )
        try:
            if register_new_vendor:
                record = persist_approved_vendor(
                    saved_path.name,
                    original_name,
                    user_id=session.get("user_id"),
                    skip_invoice_check=True,
                )
            else:
                record = process_saved_file(
                    saved_path, original_name, skip_invoice_check=True
                )
        except Exception as e:
            logger.error("[FORCE-PROCESS] Failed on '%s': %s", original_name, e, exc_info=True)
            flash(f"Failed to process '{original_name}': {e}", "danger")
            return

        invoice_id = record.get("invoice_id")
        if invoice_id is None:
            if record.get("status") == "vendor_not_registered":
                logger.info("[FORCE-PROCESS] '%s' requires vendor registration", original_name)
                _remember_pending_new_vendor([record])
                return
            reason = (
                record.get("_extraction_error")
                or record.get("_db_error")
                or record.get("status")
                or "unknown error"
            )
            logger.warning("[FORCE-PROCESS] '%s' not saved: %s", original_name, reason)
            flash(
                f"Processed '{original_name}' but nothing was saved: {reason}",
                "warning",
            )
            return

        session["current_invoice_ids"] = [int(invoice_id)]
        session.modified = True
        _flash_vendor_registrations([record])
        from vim.extraction.rejections import DECISION_PROCEEDED, mark_decision
        mark_decision(
            saved_path.name, DECISION_PROCEEDED, user_id=session.get("user_id")
        )

        try:
            from vim.validation_setup.validation.run_validation import run_validation
            logger.info("[FORCE-PROCESS] Triggering validation for invoice_id=%s", invoice_id)
            run_validation(invoice_ids=[int(invoice_id)])
            flash(
                f"Processed '{original_name}' as an invoice and saved it "
                f"(invoice ID {invoice_id}).",
                "success",
            )
        except Exception as e:
            logger.error("[FORCE-PROCESS] Validation failed for invoice_id=%s: %s", invoice_id, e, exc_info=True)
            flash(
                f"Saved '{original_name}' (invoice ID {invoice_id}), "
                f"but validation failed: {e}",
                "danger",
            )

    def _document_type_label(record):
        """Prefer the label printed on the document, fall back to the code."""
        from vim.extraction.schema import DOCUMENT_TYPE_CODES

        label = (record.get("document_type") or "").strip()
        if label:
            return label

        code = record.get("document_type_code")
        return DOCUMENT_TYPE_CODES.get(code, "—")

    def _extraction_row_status(record):
        if record.get("_extraction_error"):
            return "Failed"
        if record.get("status") in ("empty", "irrelevant") or record.get("_auto_rejected"):
            return "AutoRejected"
        if record.get("status") in (
            "incomplete_header",
            "not_invoice",
            "vendor_not_registered",
        ):
            return "Held"
        if record.get("_validation_issues"):
            return "NeedsReview"
        return "Success"

    # ---------------- INVOICE DATA EXTRACTION REVIEW ----------------
    @app.route('/admin/invoice_extraction', methods=['GET'])
    @admin_required
    def admin_invoice_extraction():
        from vim.extraction.json_store import load_all, ENRICHED_PATH

        records = load_all()
        rows = []
        for i, rec in enumerate(reversed(records)):
            rows.append({
                "index": len(records) - 1 - i,
                "file_name": rec.get("file_name") or rec.get("stored_file_name") or "—",
                "document_type": _document_type_label(rec),
                "vendor_name": rec.get("vendor_name") or "—",
                "invoice_number": rec.get("invoice_number") or "—",
                "invoice_date": rec.get("invoice_date") or "—",
                "amount": rec.get("total_due") or "—",
                "currency": rec.get("currency") or "",
                "status": _extraction_row_status(rec),
                "line_item_count": len(rec.get("line_items") or []),
            })

        return render_template(
            'invoice_extraction.html',
            extractions=rows,
            json_path=str(ENRICHED_PATH),
        )

    @app.route('/admin/invoice_extraction/<int:record_index>', methods=['GET'])
    @admin_required
    def admin_invoice_extraction_detail(record_index):
        import json
        from vim.extraction.json_store import load_all

        records = load_all()
        if record_index < 0 or record_index >= len(records):
            flash("Extraction record not found.", "warning")
            return redirect(url_for('admin_invoice_extraction'))

        from vim.extraction.schema import HEADER_FIELD_GROUPS

        record = records[record_index]
        return render_template(
            'invoice_extraction_detail.html',
            record=record,
            record_index=record_index,
            record_json=json.dumps(record, indent=2, default=str),
            header_field_groups=HEADER_FIELD_GROUPS,
        )

    @app.route('/admin/invoice_extraction/download', methods=['GET'])
    @admin_required
    def admin_invoice_extraction_download():
        from flask import send_file
        from vim.extraction.json_store import ENRICHED_PATH, load_all, save_all

        if not ENRICHED_PATH.exists():
            save_all(load_all())
        if not ENRICHED_PATH.exists():
            flash("No extractions yet. Upload an invoice first.", "warning")
            return redirect(url_for('admin_invoice_upload'))

        return send_file(ENRICHED_PATH, as_attachment=True, download_name="enriched.json")

    # ---------------- REJECTED DOCUMENTS ----------------
    @app.route('/admin/rejected_documents', methods=['GET'])
    @admin_required
    def admin_rejected_documents():
        from vim.extraction.rejections import (
            CATEGORY_AUTO,
            CATEGORY_LABELS,
            CATEGORY_HINTS,
            CATEGORY_NEEDS_REVIEW,
            CATEGORY_NOT_INVOICE,
            categorize_rejection,
            decision_label,
            reason_label,
        )

        rows = (
            RejectedDocument.query
            .order_by(RejectedDocument.CreatedDate.desc())
            .all()
        )
        groups = {
            CATEGORY_AUTO: [],
            CATEGORY_NOT_INVOICE: [],
            CATEGORY_NEEDS_REVIEW: [],
        }
        for row in rows:
            groups[categorize_rejection(row)].append(row)
        return render_template(
            'rejected_documents.html',
            groups=groups,
            category_order=[CATEGORY_AUTO, CATEGORY_NOT_INVOICE, CATEGORY_NEEDS_REVIEW],
            category_labels=CATEGORY_LABELS,
            category_hints=CATEGORY_HINTS,
            reason_label=reason_label,
            decision_label=decision_label,
            total=len(rows),
        )

    @app.route('/admin/rejected_documents/<int:rejection_id>', methods=['GET'])
    @admin_required
    def admin_rejected_document_detail(rejection_id):
        import json
        from vim.extraction.rejections import decision_label, reason_label

        row = db.session.get(RejectedDocument, rejection_id)
        if row is None:
            flash("Rejected document not found.", "warning")
            return redirect(url_for('admin_rejected_documents'))

        from vim.extraction.resolve import continue_action
        from vim.extraction.service import resolve_pending_upload
        from vim.extraction.vendors import registered_vendor_names
        from vim_database.models import Invoice

        payload = row.ExtractedJson or {}
        action = continue_action(row)
        duplicate = None
        if action and row.InvoiceNumber:
            duplicate = Invoice.query.filter_by(InvoiceNumber=row.InvoiceNumber).first()
        return render_template(
            'rejected_document_detail.html',
            row=row,
            payload=payload,
            payload_json=json.dumps(payload, indent=2, default=str),
            reason_label=reason_label,
            decision_label=decision_label,
            action=action,
            duplicate=duplicate,
            has_file=resolve_pending_upload(row.StoredFileName) is not None,
            vendor_names=registered_vendor_names() if action == 'vendor' else [],
        )

    @app.route('/admin/rejected_documents/<int:rejection_id>/resolve', methods=['POST'])
    @admin_required
    def admin_rejected_document_resolve(rejection_id):
        from vim.extraction.resolve import resolve

        outcome = resolve(
            rejection_id,
            request.form.get('action') or '',
            vendor_name=request.form.get('vendor_name') or '',
            user_id=session.get('user_id'),
        )
        flash(outcome.message, outcome.level)
        if outcome.invoice_id is None:
            return redirect(url_for('admin_rejected_document_detail', rejection_id=rejection_id))
        session['current_invoice_ids'] = [outcome.invoice_id]
        return redirect(url_for('admin_invoice_validation'))

    @app.route('/admin/rejected_documents/<int:rejection_id>/file', methods=['GET'])
    @admin_required
    def admin_rejected_document_file(rejection_id):
        from io import BytesIO
        from flask import send_file
        from vim.extraction import config as extraction_config
        from vim.extraction.service import resolve_pending_upload

        row = db.session.get(RejectedDocument, rejection_id)
        path = resolve_pending_upload(row.StoredFileName) if row else None
        if path is None:
            return Response("File not found.", status=404, mimetype='text/plain')

        # Only PDF and images open in the browser: an HTML upload must not run here.
        ext = path.suffix.lower()
        inline = ext == '.pdf' or ext in extraction_config.IMAGE_EXTENSIONS
        response = send_file(
            BytesIO(path.read_bytes()),   # from memory: Windows locks open files
            mimetype=mimetypes.guess_type(path.name)[0] or 'application/octet-stream',
            as_attachment=not inline,
            download_name=row.FileName,
        )
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response


    # ---------------- INVOICE VALIDATION ----------------
    @app.route('/admin/invoice_validation', methods=['GET'])
    @admin_required
    def admin_invoice_validation():
        from collections import OrderedDict
        from vim.extraction import jobs

        def _coerce_ids(values):
            ids = []
            for value in values or []:
                try:
                    ids.append(int(value))
                except (TypeError, ValueError):
                    continue
            return list(dict.fromkeys(ids))

        # Last bulk batch wins over a stale one-invoice session cookie.
        current_invoice_ids = (
            jobs.get_last_completed_invoice_ids()
            or _coerce_ids(session.get("current_invoice_ids"))
        )

        if len(current_invoice_ids) <= 1:
            from datetime import timedelta
            from vim.timezone import get_ist_now

            cutoff = get_ist_now() - timedelta(hours=4)
            recent_docs = (
                InvoiceDocument.query.filter(
                    InvoiceDocument.UploadDate >= cutoff
                )
                .order_by(InvoiceDocument.UploadDate.asc())
                .all()
            )
            recent_ids = list(dict.fromkeys(doc.InvoiceID for doc in recent_docs))
            if len(recent_ids) > len(current_invoice_ids):
                current_invoice_ids = recent_ids

        if not current_invoice_ids:
            recent = (
                db.session.query(ValidationResult.InvoiceID)
                .order_by(ValidationResult.ValidationID.desc())
                .limit(400)
                .all()
            )
            current_invoice_ids = list(
                dict.fromkeys(row[0] for row in recent)
            )[:40]

        if current_invoice_ids:
            session["current_invoice_ids"] = current_invoice_ids
            session.modified = True

        logger.info(
            "[VALIDATION-UI] Showing results for invoice IDs: %s",
            current_invoice_ids,
        )

        if not current_invoice_ids:
            return render_template(
                "invoice_validation.html",
                validation_results=[],
                invoice_groups=[],
            )

        validation_results = (
            ValidationResult.query.filter(
                ValidationResult.InvoiceID.in_(current_invoice_ids)
            )
            .order_by(
                ValidationResult.InvoiceID.asc(),
                ValidationResult.ValidationID.asc(),
            )
            .all()
        )

        have_ids = {row.InvoiceID for row in validation_results}
        missing_ids = [iid for iid in current_invoice_ids if iid not in have_ids]
        if missing_ids:
            try:
                from vim.validation_setup.validation.run_validation import (
                    run_validation,
                )
                logger.info(
                    "[VALIDATION-UI] Missing rows for IDs %s — re-running validation",
                    missing_ids,
                )
                run_validation(invoice_ids=missing_ids)
                validation_results = (
                    ValidationResult.query.filter(
                        ValidationResult.InvoiceID.in_(current_invoice_ids)
                    )
                    .order_by(
                        ValidationResult.InvoiceID.asc(),
                        ValidationResult.ValidationID.asc(),
                    )
                    .all()
                )
            except Exception:
                logger.exception(
                    "[VALIDATION-UI] Re-run of validation failed for IDs %s",
                    missing_ids,
                )

        grouped = OrderedDict()
        for result in validation_results:
            grouped.setdefault(result.InvoiceID, []).append({
                "validation_id": result.ValidationID,
                "invoice_id": result.InvoiceID,
                "invoice_number": result.InvoiceNumber,
                "validation_type": result.ValidationType,
                "status": result.ValidationStatus,
                "message": result.ValidationMessage,
                "validation_date": result.ValidationDate,
            })

        invoice_groups = []
        seen = set()
        for iid in current_invoice_ids:
            if iid in grouped and iid not in seen:
                rows = grouped[iid]
                invoice_groups.append({
                    "invoice_id": iid,
                    "invoice_number": rows[0]["invoice_number"],
                    "results": rows,
                })
                seen.add(iid)
        for iid, rows in grouped.items():
            if iid not in seen:
                invoice_groups.append({
                    "invoice_id": iid,
                    "invoice_number": rows[0]["invoice_number"],
                    "results": rows,
                })

        rows = [row for group in invoice_groups for row in group["results"]]
        logger.info(
            "[VALIDATION-UI] Records displayed: %d across %d invoice(s)",
            len(rows), len(invoice_groups),
        )

        return render_template(
            "invoice_validation.html",
            validation_results=rows,
            invoice_groups=invoice_groups,
        )


    # ─────────────────────────────────────────────────────────────────────────────
    # RAG — AI Assistant  (Single Unified Vector Store + Gemini RAG Chatbot)
    # ─────────────────────────────────────────────────────────────────────────────

    @app.route('/admin/ai_assistant', methods=['GET'])
    @app.route('/ai_assistant', methods=['GET'])
    def admin_ai_assistant():
        """Single UI AI RAG Chatbot interface with dynamic IST greeting."""
        now = get_ist_now()
        h = now.hour
        if 4 <= h < 12:
            period = "morning"
        elif 12 <= h < 17:
            period = "afternoon"
        else:
            period = "evening"
        greeting = f"Good {period}"
        logger.info("[RAG-WEB] Loaded AI Assistant page (greeting='%s')", greeting)
        return render_template('vim_rag_assistant.html', greeting=greeting)

    @app.route('/upload', methods=['POST', 'OPTIONS'])
    @app.route('/admin/rag_upload', methods=['POST', 'OPTIONS'])
    def rag_multi_upload():
        """Batch upload multiple invoice files (PDF, TXT, JPG, PNG) into the unified vector store."""
        if request.method == 'OPTIONS':
            resp = make_response('', 204)
            resp.headers['Access-Control-Allow-Origin'] = '*'
            resp.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
            return resp

        import io as _io
        from pathlib import Path as _Path
        from vim.rag.store import ingest_invoice

        files = request.files.getlist('files') or request.files.getlist('invoice_files')
        if not files or all(not f.filename for f in files):
            logger.warning("[RAG-UPLOAD] Upload request with no valid files.")
            res = jsonify({"success": False, "error": "No files provided", "ingested": [], "errors": []})
            res.headers['Access-Control-Allow-Origin'] = '*'
            return res, 400

        logger.info("[RAG-UPLOAD] Processing batch upload of %d file(s)", len(files))
        ingested = []
        errors = []

        for f in files:
            if not f.filename:
                continue

            fname = f.filename
            stem = _Path(fname).stem
            content = f.read()
            text = ""

            try:
                if fname.lower().endswith('.pdf'):
                    from pypdf import PdfReader
                    reader = PdfReader(_io.BytesIO(content))
                    text = "\n".join(page.extract_text() or "" for page in reader.pages)
                    logger.debug("[RAG-UPLOAD] Extracted %d chars from PDF '%s'", len(text), fname)
                elif fname.lower().endswith('.txt'):
                    text = content.decode('utf-8', errors='replace')
                    logger.debug("[RAG-UPLOAD] Decoded %d chars from TXT '%s'", len(text), fname)
                elif any(fname.lower().endswith(ext) for ext in ['.png', '.jpg', '.jpeg', '.tiff', '.tif', '.bmp', '.webp']):
                    # Use Gemini Vision to extract actual text from scanned invoice images
                    try:
                        import google.generativeai as _genai
                        from PIL import Image as _Image
                        from vim.extraction import config as _ext_config

                        _gemini_key = (
                            os.environ.get("GEMINI_API_KEY", "")
                            or _ext_config.read_gemini_key()
                        )
                        if _gemini_key:
                            _genai.configure(api_key=_gemini_key)
                            img = _Image.open(_io.BytesIO(content))
                            vision_model = _genai.GenerativeModel("gemini-2.0-flash")
                            ocr_response = vision_model.generate_content(
                                [
                                    "Extract ALL text from this scanned invoice image. "
                                    "Include every field: invoice number, date, vendor name, line items, "
                                    "amounts, tax, total, payment terms, bank details, and any other text. "
                                    "Return only the extracted text, no commentary.",
                                    img,
                                ],
                            )
                            text = ocr_response.text.strip() if ocr_response.text else ""
                            logger.info("[RAG-UPLOAD] Gemini Vision OCR extracted %d chars from image '%s'", len(text), fname)
                        else:
                            text = f"Scanned Invoice Document: {fname} (OCR unavailable — GEMINI_API_KEY not set)"
                            logger.warning("[RAG-UPLOAD] No GEMINI_API_KEY for Vision OCR on '%s'", fname)
                    except Exception as ocr_err:
                        logger.warning("[RAG-UPLOAD] Gemini Vision OCR failed for '%s': %s, using fallback", fname, ocr_err)
                        try:
                            from PIL import Image as _Image2
                            img2 = _Image2.open(_io.BytesIO(content))
                            text = f"Scanned Invoice Image: {fname} (Resolution: {img2.size[0]}x{img2.size[1]}, OCR failed)"
                        except Exception:
                            text = f"Scanned Invoice Document: {fname}"
                else:
                    err_msg = "Unsupported file format. Please upload PDF, TXT, or images."
                    logger.warning("[RAG-UPLOAD] %s: %s", fname, err_msg)
                    errors.append({"filename": fname, "error": err_msg})
                    continue

                if not text.strip():
                    err_msg = "File was empty or no text could be extracted."
                    logger.warning("[RAG-UPLOAD] %s: %s", fname, err_msg)
                    errors.append({"filename": fname, "error": err_msg})
                    continue

                chunks = ingest_invoice(invoice_number=stem, text=text, filename=fname)
                ingested.append({"filename": fname, "invoice_number": stem, "chunks": chunks})
                logger.info("[RAG-UPLOAD] Successfully ingested '%s' -> %d chunks", fname, chunks)

            except Exception as e:
                logger.error("[RAG-UPLOAD] Error processing '%s': %s", fname, e)
                errors.append({"filename": fname, "error": str(e)})

        logger.info("[RAG-UPLOAD] Batch complete: %d succeeded, %d failed", len(ingested), len(errors))
        res = jsonify({
            "success": len(ingested) > 0,
            "ingested": ingested,
            "errors": errors,
        })
        res.headers['Access-Control-Allow-Origin'] = '*'
        return res

    @app.route('/chat', methods=['POST', 'OPTIONS'])
    @app.route('/admin/rag_chat', methods=['POST', 'OPTIONS'])
    def rag_chat_stream():
        """SSE streaming endpoint for AI RAG Chatbot queries (supports Gemini & vLLM/Colab)."""
        if request.method == 'OPTIONS':
            resp = make_response('', 204)
            resp.headers['Access-Control-Allow-Origin'] = '*'
            resp.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
            return resp

        from vim.rag.query_crew import stream_rag_chat

        data = request.get_json(silent=True) or {}
        messages = data.get('messages', [])
        filter_doc_id = data.get('filter_doc_id')
        writing_style = data.get('writing_style', 'default')
        citations = data.get('citations', False)
        custom_model = data.get('model')
        custom_endpoint = data.get('custom_endpoint')
        vllm_api_key = data.get('vllm_api_key')
        provider = data.get('provider')

        logger.info("[RAG-STREAM] SSE request (msgs=%d, style='%s', citations=%s, model='%s', endpoint='%s', provider='%s')",
                    len(messages), writing_style, citations, custom_model, custom_endpoint, provider)

        def generate():
            for chunk in stream_rag_chat(
                messages=messages,
                filter_doc_id=filter_doc_id,
                writing_style=writing_style,
                citations=citations,
                custom_model=custom_model,
                custom_endpoint=custom_endpoint,
                vllm_api_key=vllm_api_key,
                provider=provider,
            ):
                yield chunk

        return Response(
            generate(),
            mimetype='text/event-stream',
            headers={
                'Cache-Control': 'no-cache',
                'X-Accel-Buffering': 'no',
                'Connection': 'keep-alive',
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Headers': 'Content-Type, Authorization',
            }
        )

    @app.route('/test-vllm', methods=['POST', 'OPTIONS'])
    @app.route('/admin/test-vllm', methods=['POST', 'OPTIONS'])
    def test_vllm_connection():
        """Test connectivity to a custom vLLM / Colab Ngrok endpoint."""
        if request.method == 'OPTIONS':
            resp = make_response('', 204)
            resp.headers['Access-Control-Allow-Origin'] = '*'
            resp.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
            return resp

        import requests
        data = request.get_json(silent=True) or {}
        endpoint = (data.get('endpoint') or '').strip().rstrip('/')
        api_key = data.get('api_key') or 'EMPTY'

        if not endpoint:
            res = jsonify({'success': False, 'error': 'Endpoint URL cannot be empty.'})
            res.headers['Access-Control-Allow-Origin'] = '*'
            return res, 400

        # Construct models probe URL
        if endpoint.endswith('/v1'):
            probe_url = f"{endpoint}/models"
        elif '/v1/' in endpoint:
            probe_url = endpoint.split('/v1/')[0] + '/v1/models'
        else:
            probe_url = f"{endpoint}/v1/models"

        headers = {
            'Authorization': f'Bearer {api_key}',
            'ngrok-skip-browser-warning': 'true',
        }

        try:
            logger.info("[VLLM-TEST] Probing vLLM endpoint: %s", probe_url)
            resp = requests.get(probe_url, headers=headers, timeout=5)
            if resp.status_code == 200:
                body = resp.json()
                models = [m.get('id') for m in body.get('data', [])] if isinstance(body.get('data'), list) else []
                res = jsonify({
                    'success': True,
                    'status': 'online',
                    'models': models,
                    'message': f"Connected successfully! Found {len(models)} model(s)."
                })
            else:
                res = jsonify({
                    'success': False,
                    'status': 'error',
                    'error': f"HTTP {resp.status_code}: {resp.text[:150]}"
                })
        except requests.exceptions.ConnectionError:
            res = jsonify({
                'success': False,
                'status': 'offline',
                'error': 'Connection refused. Ensure the Colab vLLM server & Ngrok tunnel are running.'
            })
        except Exception as e:
            res = jsonify({
                'success': False,
                'status': 'error',
                'error': str(e)
            })

        res.headers['Access-Control-Allow-Origin'] = '*'
        return res

    @app.route('/llm-info', methods=['GET', 'OPTIONS'])
    @app.route('/admin/llm-info', methods=['GET', 'OPTIONS'])
    def rag_llm_info():
        """Returns model info, active backend provider, and unified store statistics."""
        if request.method == 'OPTIONS':
            resp = make_response('', 204)
            resp.headers['Access-Control-Allow-Origin'] = '*'
            resp.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
            return resp

        import os
        from vim.rag.store import get_store_stats

        provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
        vllm_url = os.getenv("VLLM_BASE_URL", "").strip()
        vllm_model = os.getenv("VLLM_MODEL", "Qwen/Qwen2.5-3B-Instruct")
        gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")

        active_backend = "vllm" if provider == "vllm" or vllm_url else "gemini"
        active_model = vllm_model if active_backend == "vllm" else gemini_model

        stats = get_store_stats()
        logger.debug("[RAG-INFO] Probe requested: backend='%s', model='%s', total_chunks=%d",
                     active_backend, active_model, stats.get('total_chunks', 0))

        res = jsonify({
            "backend": active_backend,
            "provider": provider,
            "model": active_model,
            "base_url": vllm_url,
            "stats": stats,
        })
        res.headers['Access-Control-Allow-Origin'] = '*'
        return res

    # Legacy form routes for backward compatibility
    @app.route('/admin/rag_ingest', methods=['POST'])
    @admin_required
    def admin_rag_ingest():
        return redirect(url_for('admin_ai_assistant'))

    @app.route('/admin/rag_query', methods=['POST'])
    @admin_required
    def admin_rag_query():
        return redirect(url_for('admin_ai_assistant'))

    # ─────────────────────────────────────────────────────────────────────────────
    # VALIDATION ISSUES API  (serves the Event Browser on /admin/issues)
    # Reads from the main vim_database.sqlite → validation_result table
    # ─────────────────────────────────────────────────────────────────────────────

    @app.route('/api/validation/results', methods=['GET'])
    @admin_required
    def api_validation_list():
        """Paginated, filtered list of ValidationResult records."""
        from vim_database.models import ValidationResult
        from datetime import datetime, timedelta
        from sqlalchemy import or_

        q           = request.args.get('q', '').strip()
        status      = request.args.get('status', '').strip()
        vtype       = request.args.get('type', '').strip()
        time_range  = request.args.get('time', '').strip()
        page        = max(1, int(request.args.get('page', 1)))
        page_size   = min(500, max(1, int(request.args.get('page_size', 25))))

        from flask import jsonify as _jsonify
        query = db.session.query(ValidationResult)

        if q:
            like = f"%{q}%"
            query = query.filter(
                or_(
                    ValidationResult.InvoiceNumber.ilike(like),
                    ValidationResult.ValidationID.cast(db.String).ilike(like),
                )
            )
        if status:
            query = query.filter(ValidationResult.ValidationStatus.ilike(status))
        if vtype:
            query = query.filter(ValidationResult.ValidationType.ilike(vtype))
        if time_range:
            time_map = {
                '15m': timedelta(minutes=15),
                '1h':  timedelta(hours=1),
                '24h': timedelta(hours=24),
                '3d':  timedelta(days=3),
            }
            delta = time_map.get(time_range)
            if delta:
                cutoff = get_ist_now() - delta
                query = query.filter(ValidationResult.ValidationDate >= cutoff)

        total = query.count()
        records = (
            query.order_by(ValidationResult.ValidationDate.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        items = []
        for r in records:
            items.append({
                'id':              r.ValidationID,
                'invoice_id':      r.InvoiceID,
                'invoice_number':  r.InvoiceNumber,
                'validation_type': r.ValidationType,
                'status':          r.ValidationStatus,
                'message':         r.ValidationMessage,
                'details':         r.ValidationDetails,
                'validation_date': r.ValidationDate.isoformat() if r.ValidationDate else None,
            })

        return _jsonify({
            'total':     total,
            'page':      page,
            'page_size': page_size,
            'items':     items,
        })

    @app.route('/api/validation/results/<int:validation_id>', methods=['GET'])
    @admin_required
    def api_validation_detail(validation_id):
        """Return full detail for a single ValidationResult record along with linked invoice info."""
        from vim_database.models import ValidationResult, Invoice
        from flask import jsonify as _jsonify

        r = db.session.get(ValidationResult, validation_id)
        if not r:
            return _jsonify({'error': 'Validation result not found'}), 404

        inv = db.session.get(Invoice, r.InvoiceID) if r.InvoiceID else None
        if not inv and r.InvoiceNumber:
            inv = Invoice.query.filter_by(InvoiceNumber=r.InvoiceNumber).first()

        vendor = inv.vendor if (inv and inv.vendor) else None
        invoice_info = {
            'invoice_id': inv.InvoiceID if inv else r.InvoiceID,
            'invoice_number': inv.InvoiceNumber if inv else r.InvoiceNumber,
            'vendor_id': inv.VendorID if inv else None,
            'vendor_name': vendor.VendorName if vendor else None,
            'po_number': inv.PONumber if inv else None,
            'invoice_amount': float(inv.InvoiceAmount) if (inv and inv.InvoiceAmount is not None) else None,
            'net_amount': float(inv.NetAmount) if (inv and inv.NetAmount is not None) else None,
            'tax_amount': float(inv.TaxAmount) if (inv and inv.TaxAmount is not None) else None,
            'due_date': inv.DueDate.isoformat() if (inv and inv.DueDate) else None,
            'invoice_date': inv.InvoiceDate.isoformat() if (inv and inv.InvoiceDate) else None,
            'payment_terms': inv.PaymentTerms if inv else None,
        } if inv else {
            'invoice_id': r.InvoiceID,
            'invoice_number': r.InvoiceNumber,
        }

        actual_inv_id = inv.InvoiceID if inv else r.InvoiceID
        actual_inv_number = inv.InvoiceNumber if inv else r.InvoiceNumber
        return _jsonify({
            'id':              r.ValidationID,
            'invoice_id':      actual_inv_id,
            'invoice_number':  actual_inv_number,
            'validation_type': r.ValidationType,
            'status':          r.ValidationStatus,
            'message':         r.ValidationMessage,
            'details':         r.ValidationDetails,
            'validation_date': r.ValidationDate.isoformat() if r.ValidationDate else None,
            'invoice_info':    invoice_info,
        })

    @app.route('/api/validation/override/<int:validation_id>', methods=['POST'])
    @admin_required
    def api_validation_override(validation_id):
        """Admin override / mark exception as resolved."""
        from vim_database.models import ValidationResult
        from flask import jsonify as _jsonify

        r = db.session.get(ValidationResult, validation_id)
        if not r:
            return _jsonify({'error': 'Validation result not found'}), 404

        data = request.get_json(silent=True) or {}
        new_status = data.get('status', 'PASSED').upper()
        note = (data.get('note') or '').strip()
        admin_user = session.get('username', 'admin')
        now_str = get_ist_now().strftime('%d-%b-%Y %H:%M IST')

        details = dict(r.ValidationDetails or {})
        details['admin_override'] = {
            'overridden_by': admin_user,
            'overridden_at': now_str,
            'previous_status': r.ValidationStatus,
            'note': note or 'Admin marked exception as resolved'
        }

        r.ValidationStatus = new_status
        r.ValidationDetails = details
        if note:
            r.ValidationMessage = f"[RESOLVED by {admin_user}]: {note}"
        else:
            r.ValidationMessage = f"[RESOLVED by {admin_user} on {now_str}]"

        db.session.commit()
        logger.info("[OVERRIDE] ValidationID=%d overridden to status='%s' by user='%s'",
                    validation_id, new_status, admin_user)

        return _jsonify({
            'success': True,
            'id': r.ValidationID,
            'status': r.ValidationStatus,
            'message': r.ValidationMessage,
            'details': r.ValidationDetails,
        })

    @app.route('/api/validation/edit_invoice/<int:invoice_id>', methods=['POST'])
    @admin_required
    def api_validation_edit_invoice(invoice_id):
        """Manual edit/entry of extracted invoice fields and sync back to database and enriched.json."""
        from vim_database.models import Invoice, ValidationResult
        from vim.extraction.json_store import load_all, save_all
        from datetime import datetime
        from flask import jsonify as _jsonify

        inv = db.session.get(Invoice, invoice_id)
        if not inv:
            return _jsonify({'error': 'Invoice not found'}), 404

        data = request.get_json(silent=True) or {}

        if 'invoice_number' in data and data['invoice_number']:
            inv.InvoiceNumber = str(data['invoice_number']).strip()
            ValidationResult.query.filter_by(InvoiceID=invoice_id).update({
                'InvoiceNumber': inv.InvoiceNumber
            })

        if 'invoice_amount' in data and data['invoice_amount'] is not None:
            try:
                inv.InvoiceAmount = float(data['invoice_amount'])
            except (ValueError, TypeError):
                pass

        if 'net_amount' in data and data['net_amount'] is not None:
            try:
                inv.NetAmount = float(data['net_amount'])
            except (ValueError, TypeError):
                pass

        if 'tax_amount' in data and data['tax_amount'] is not None:
            try:
                inv.TaxAmount = float(data['tax_amount'])
            except (ValueError, TypeError):
                pass

        if 'due_date' in data and data['due_date']:
            try:
                inv.DueDate = datetime.strptime(data['due_date'], '%Y-%m-%d').date()
            except Exception:
                pass

        if 'payment_terms' in data:
            inv.PaymentTerms = str(data['payment_terms']).strip()

        # Either edit can change the term days, so recompute after both.
        if 'payment_terms' in data or ('due_date' in data and data['due_date']):
            from vim.extraction.due_date import apply_due_date

            apply_due_date(inv)

        if 'po_number' in data and data['po_number']:
            inv.PONumber = str(data['po_number']).strip()

        db.session.commit()

        # Sync back to enriched.json for re-validation consistency
        records = load_all()
        updated_in_json = False
        for rec in records:
            if rec.get('invoice_id') == invoice_id or rec.get('invoice_number') == inv.InvoiceNumber:
                if 'invoice_number' in data and data['invoice_number']:
                    rec['invoice_number'] = inv.InvoiceNumber
                if 'invoice_amount' in data and data['invoice_amount'] is not None:
                    rec['invoice_amount'] = float(data['invoice_amount'])
                    rec['total_amount'] = float(data['invoice_amount'])
                if 'net_amount' in data and data['net_amount'] is not None:
                    rec['net_amount'] = float(data['net_amount'])
                if 'tax_amount' in data and data['tax_amount'] is not None:
                    rec['tax_amount'] = float(data['tax_amount'])
                if 'due_date' in data and data['due_date']:
                    rec['due_date'] = str(data['due_date'])
                if 'payment_terms' in data:
                    rec['payment_terms'] = str(data['payment_terms'])
                if 'po_number' in data and data['po_number']:
                    rec['po_number'] = str(data['po_number']).strip()
                updated_in_json = True
                break

        if updated_in_json:
            save_all(records)

        logger.info("[MANUAL-EDIT] InvoiceID=%d manually updated by user='%s'",
                    invoice_id, session.get('username', 'admin'))

        return _jsonify({
            'success': True,
            'message': 'Invoice fields successfully updated.',
            'invoice_id': inv.InvoiceID,
            'invoice_number': inv.InvoiceNumber,
            'invoice_amount': float(inv.InvoiceAmount) if inv.InvoiceAmount is not None else None,
            'net_amount': float(inv.NetAmount) if inv.NetAmount is not None else None,
            'tax_amount': float(inv.TaxAmount) if inv.TaxAmount is not None else None,
            'due_date': inv.DueDate.isoformat() if inv.DueDate else None,
        })

    @app.route('/api/validation/rerun/<int:invoice_id>', methods=['POST'])
    @admin_required
    def api_validation_rerun(invoice_id):
        """Re-run validation pipeline for a specific invoice."""
        from vim.validation_setup.validation.run_validation import run_validation
        from vim_database.models import ValidationResult
        from flask import jsonify as _jsonify

        logger.info("[RERUN] Triggering validation re-run for InvoiceID=%d", invoice_id)
        try:
            success = run_validation(invoice_ids=[invoice_id])
            results = ValidationResult.query.filter_by(InvoiceID=invoice_id).all()
            items = []
            for r in results:
                items.append({
                    'id': r.ValidationID,
                    'invoice_id': r.InvoiceID,
                    'invoice_number': r.InvoiceNumber,
                    'validation_type': r.ValidationType,
                    'status': r.ValidationStatus,
                    'message': r.ValidationMessage,
                    'details': r.ValidationDetails,
                    'validation_date': r.ValidationDate.isoformat() if r.ValidationDate else None,
                })
            return _jsonify({
                'success': True,
                'message': f'Validation re-run complete for Invoice #{invoice_id}.',
                'items': items,
            })
        except Exception as e:
            logger.error("[RERUN] Error re-running validation for InvoiceID=%d: %s", invoice_id, e, exc_info=True)
            return _jsonify({'success': False, 'error': str(e)}), 500

    @app.route('/api/validation/facets', methods=['GET'])
    @admin_required
    def api_validation_facets():
        """Distinct values for ValidationStatus and ValidationType filter dropdowns."""
        from vim_database.models import ValidationResult
        from flask import jsonify as _jsonify

        statuses = [
            r[0] for r in
            db.session.query(ValidationResult.ValidationStatus).distinct().all()
            if r[0]
        ]
        types = [
            r[0] for r in
            db.session.query(ValidationResult.ValidationType).distinct().all()
            if r[0]
        ]

        return _jsonify({'statuses': statuses, 'types': types})

    # ---------------- INVOICE DOCUMENT RESOLVER HELPER ----------------
    def _resolve_document_path(storage_path, filename=None):
        if not storage_path and not filename:
            return None
        from vim.extraction import config as extraction_config
        upload_dir = extraction_config.UPLOAD_DIR

        if storage_path:
            p = Path(storage_path)
            if p.is_file():
                return p
            candidate = (upload_dir / p.name).resolve()
            if candidate.is_file():
                return candidate

        names = []
        if filename:
            names.append(Path(filename).name)
        if storage_path:
            names.append(Path(storage_path).name)
        seen = set()
        for name in names:
            if not name or name in seen:
                continue
            seen.add(name)
            direct = (upload_dir / name).resolve()
            if direct.is_file():
                return direct
            matches = [p for p in upload_dir.glob(f"*_{name}") if p.is_file()]
            if len(matches) == 1:
                return matches[0]
            if matches:
                return max(matches, key=lambda p: p.stat().st_mtime)
        return None

    def _preview_table_rows(file_path, ext):
        if ext in ("csv", "tsv"):
            import csv
            delimiter = "\t" if ext == "tsv" else ","
            with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
                sample = fh.read(4096)
                fh.seek(0)
                try:
                    dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
                    delimiter = dialect.delimiter
                except csv.Error:
                    pass
                rows = list(csv.reader(fh, delimiter=delimiter))
            return [row for row in rows if any((cell or "").strip() for cell in row)][:200]
        if ext in ("xlsx", "xls"):
            try:
                from openpyxl import load_workbook
                wb = load_workbook(file_path, read_only=True, data_only=True)
                sheet = wb.active
                rows = []
                for i, row in enumerate(sheet.iter_rows(values_only=True)):
                    if i >= 200:
                        break
                    cells = ["" if cell is None else str(cell) for cell in row]
                    if any(cell.strip() for cell in cells):
                        rows.append(cells)
                wb.close()
                return rows
            except Exception as e:
                logger.warning("Could not preview spreadsheet %s: %s", file_path.name, e)
        return []

    def _preview_text(file_path, ext):
        if ext not in ("txt", "md", "log"):
            return ""
        try:
            return file_path.read_text(encoding="utf-8-sig", errors="replace")[:20000]
        except Exception:
            return ""

    # ---------------- VIEW INVOICE (NEW WINDOW) ----------------
    @app.route('/admin/invoice/<int:invoice_id>/view', methods=['GET'])
    @admin_required
    def admin_invoice_view(invoice_id):
        """Display only the original invoice document like a viewer without extraneous UI contents."""
        from vim_database.models import Invoice, InvoiceDocument
        inv = db.session.get(Invoice, invoice_id)
        if not inv:
            flash(f"Invoice #{invoice_id} not found.", "warning")
            return redirect(url_for('admin_vim_issues'))

        doc = InvoiceDocument.query.filter_by(InvoiceID=invoice_id).first()

        doc_exists = False
        doc_ext = ""
        resolved_p = None
        if doc:
            resolved_p = _resolve_document_path(doc.StoragePath, doc.FileName)
            doc_exists = resolved_p is not None
            if resolved_p:
                doc_ext = resolved_p.suffix.lower().lstrip('.')

        # For PDF and Image documents, redirect directly to document stream for native full-window viewer
        if doc_exists and doc_ext in ('pdf', 'jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp', 'tiff', 'tif'):
            return redirect(url_for('admin_invoice_document', invoice_id=invoice_id))

        table_rows = []
        text_preview = ""
        if doc_exists and doc_ext in ('csv', 'tsv', 'xlsx', 'xls'):
            table_rows = _preview_table_rows(resolved_p, doc_ext)
        if doc_exists and doc_ext in ('txt', 'md', 'log'):
            text_preview = _preview_text(resolved_p, doc_ext)

        # For Word documents (DOCX), parse paragraphs & tables to display in a clean document sheet viewer
        docx_blocks = []
        if doc_exists and doc_ext in ('docx', 'doc'):
            try:
                import docx
                from docx.oxml.text.paragraph import CT_P
                from docx.oxml.table import CT_Tbl
                from docx.text.paragraph import Paragraph
                from docx.table import Table

                d = docx.Document(resolved_p)
                for child in d.element.body:
                    if isinstance(child, CT_P):
                        p_obj = Paragraph(child, d)
                        txt = p_obj.text.strip()
                        if txt:
                            docx_blocks.append({'type': 'p', 'text': txt})
                    elif isinstance(child, CT_Tbl):
                        t_obj = Table(child, d)
                        rows = []
                        for r in t_obj.rows:
                            row_cells = [cell.text.strip() for cell in r.cells]
                            if any(row_cells):
                                rows.append(row_cells)
                        if rows:
                            docx_blocks.append({'type': 'table', 'rows': rows})
            except Exception as e:
                logger.warning("Could not parse docx blocks: %s", e)

        return render_template(
            'vim_admin_invoice_view.html',
            invoice=inv,
            document=doc,
            doc_exists=doc_exists,
            doc_ext=doc_ext,
            docx_blocks=docx_blocks,
            table_rows=table_rows,
            text_preview=text_preview,
        )

    # ---------------- SERVE INVOICE DOCUMENT (PREVIEW OR DOWNLOAD) ----------------
    @app.route('/admin/invoice/<int:invoice_id>/document', methods=['GET'])
    @admin_required
    def admin_invoice_document(invoice_id):
        """Serve the raw invoice document file (PDF, image, or docx) for preview or download."""
        from vim_database.models import InvoiceDocument
        doc = InvoiceDocument.query.filter_by(InvoiceID=invoice_id).first()
        if not doc:
            return Response("No document registered for this invoice.", status=404, mimetype='text/plain')

        file_path = _resolve_document_path(doc.StoragePath, doc.FileName)
        if not file_path or not file_path.is_file():
            return Response("Document file not found on disk.", status=404, mimetype='text/plain')

        mime = mimetypes.guess_type(file_path.name)[0] or 'application/octet-stream'
        as_download = request.args.get('download', '0') == '1'
        disposition = 'attachment' if as_download else 'inline'
        download_name = doc.FileName or file_path.name

        file_bytes = file_path.read_bytes()
        response = make_response(file_bytes)
        response.headers['Content-Type'] = mime
        response.headers['Content-Disposition'] = f'{disposition}; filename="{download_name}"'
        response.headers['Accept-Ranges'] = 'bytes'
        response.headers['Content-Length'] = str(len(file_bytes))
        return response

