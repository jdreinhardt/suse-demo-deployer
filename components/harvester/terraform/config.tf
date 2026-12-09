# Lookups this module needs beyond its inputs. Whether the Harvester AMI
# exists in the target region is checked by the image resolver. Backend,
# provider and the deployment-wide inputs live in backend.tf, versions.tf and
# environment.tf.

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}

data "aws_region" "current" {}
