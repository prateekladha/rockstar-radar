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

# Ticks are gzipped to ~50-90 MB/trading-day; a 45-day retention keeps the bucket to a few GB, well
# within OCI Always-Free Object Storage (no billing). Bump only if you need a longer backtest window.
resource "oci_objectstorage_object_lifecycle_policy" "ticks_retention" {
  namespace = data.oci_objectstorage_namespace.ns.namespace
  bucket    = oci_objectstorage_bucket.ticks.name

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
    ignore_changes = [time_expires] # set once at creation; don't churn the PAR on every apply
  }
}

output "ticks_par_url" {
  value     = "https://objectstorage.${var.region}.oraclecloud.com${oci_objectstorage_preauthrequest.ticks_par.access_uri}"
  sensitive = true
}
