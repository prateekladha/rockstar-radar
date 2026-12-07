# Durable, off-node archive of the daily tick log (Scanner Architecture v2 — P2). The scanner rolls the
# day's tick log here via its node instance principal (see the IAM statements in iam.tf); tick-replay
# backtests read it OFF-NODE (no kubectl-exec truncation), and it survives PVC/node/AZ loss. Capture is
# still hot on the scanner-data PVC; this is the durable archive on top.
resource "oci_objectstorage_bucket" "ticks" {
  compartment_id = var.compartment_ocid
  namespace      = data.oci_objectstorage_namespace.ns.namespace
  name           = "${var.name}-ticks"
  access_type    = "NoPublicAccess"
  versioning     = "Disabled"
}

# OCI will not run a lifecycle (auto-expire) rule until the Object Storage service principal is granted
# rights on the bucket — without this the lifecycle policy fails `400-InsufficientServicePermissions`.
# Scoped to THIS bucket only (target.bucket.name), so it grants nothing on any other bucket.
resource "oci_identity_policy" "ticks_lifecycle" {
  compartment_id = var.compartment_ocid
  name           = "${var.name}-ticks-lifecycle"
  description    = "Let Object Storage auto-expire objects in the ${var.name} tick archive"
  statements = [
    "Allow service objectstorage-${var.region} to manage object-family in ${local.cpt} where target.bucket.name='${var.name}-ticks'",
  ]
}

# Ticks are gzipped to ~50-90 MB/trading-day; a 45-day retention keeps the bucket to a few GB, well
# within OCI Always-Free Object Storage (no billing). Bump only if you need a longer backtest window.
resource "oci_objectstorage_object_lifecycle_policy" "ticks_retention" {
  namespace = data.oci_objectstorage_namespace.ns.namespace
  bucket    = oci_objectstorage_bucket.ticks.name
  # The service-principal grant must exist (and propagate) before OCI accepts the lifecycle rule.
  depends_on = [oci_identity_policy.ticks_lifecycle]

  rules {
    name        = "expire-ticks-45d"
    action      = "DELETE"
    time_amount = 45
    time_unit   = "DAYS"
    is_enabled  = true
    target      = "objects"
    object_name_filter {
      inclusion_prefixes = ["ticks/"]
    }
  }
}

output "ticks_bucket" { value = oci_objectstorage_bucket.ticks.name }
output "ticks_namespace" { value = data.oci_objectstorage_namespace.ns.namespace }

# Bucket-scoped Pre-Authenticated Request: the scanner reads/writes the daily tick log via this single
# URL (plain HTTPS, no oci SDK — that conflicts with fyers-apiv3's aiohttp pin). It grants object
# read/write + listing on THIS bucket only. The URL is a bearer credential: store it as the k8s Secret
# the scanner reads via RADAR_TICKSTORE_PAR, and rotate it before time_expires.
resource "oci_objectstorage_preauthrequest" "ticks_par" {
  namespace             = data.oci_objectstorage_namespace.ns.namespace
  bucket                = oci_objectstorage_bucket.ticks.name
  name                  = "${var.name}-ticks-rw"
  access_type           = "AnyObjectReadWrite"
  bucket_listing_action = "ListObjects"
  time_expires          = timeadd(timestamp(), "8760h") # ~1 year from first apply
  lifecycle {
    # Both are set once at creation and must not churn the PAR (a replacement = new URL = the scanner
    # loses access until the next deploy). time_expires we set deliberately; bucket_listing_action is a
    # provider quirk — the GET API doesn't return it, so Terraform re-proposes it every plan and would
    # FORCE-REPLACE the PAR on every apply. Pin both so the PAR is stable across applies.
    ignore_changes = [time_expires, bucket_listing_action]
  }
}

output "ticks_par_url" {
  value     = "https://objectstorage.${var.region}.oraclecloud.com${oci_objectstorage_preauthrequest.ticks_par.access_uri}"
  sensitive = true
}

# Deliver the PAR URL to the scanner the SAME way as every other secret: into the Vault, which External
# Secrets syncs to rockstar-secrets[tickstore-par-url] (see externalsecret.yaml). The PAR is TF-generated
# (like the db passwords), so holding it in state is consistent with vault.tf. IMPORTANT: this must apply
# BEFORE tickRollup.enabled=true, or ESO can't resolve the key and the whole rockstar-secrets sync fails.
resource "oci_vault_secret" "ticks_par_url" {
  compartment_id = var.compartment_ocid
  vault_id       = oci_kms_vault.main.id
  key_id         = oci_kms_key.main.id
  secret_name    = "${var.name}-tickstore-par-url"
  secret_content {
    content_type = "BASE64"
    content      = base64encode("https://objectstorage.${var.region}.oraclecloud.com${oci_objectstorage_preauthrequest.ticks_par.access_uri}")
  }
}
