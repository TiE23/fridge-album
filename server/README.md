# Fridge Album - server (AWS)

Pay-per-use backend for the fridge album. Everything is one
CloudFormation stack (`fridge-album`) in **us-west-2** (Oregon - an SES
receiving region). Delete the stack and everything is gone.

```
family email -> fridge@<your album domain>
             -> SES receipt rule -> S3 inbox/
             -> Lambda processor (this repo, src/processor)
                  - allowlist check
                  - photos: convert to packed 400x300 4-color frames
                    (same pipeline as tools/convert_image.py)
                  - commands: ls, rm, pin, caption, restore, who, help
                  - album state in DynamoDB, frames + manifest in S3
                  - replies via SES
fridge units -> GET https://<api>/manifest   (x-device-token header)
             -> GET https://<api>/frame/<id> (302 to presigned S3 URL)
```

## Pieces

| Service | Job | Cost at family scale |
|---|---|---|
| SES | receive + send album mail | $0.10-$0.16 per 1,000 emails |
| Lambda | email processing, sync API | inside the permanent free tier |
| S3 | raw mail, frames, previews, manifest | a few MB, rounds to $0 |
| DynamoDB | album state, on-demand | rounds to $0 |
| API Gateway | fridge sync endpoint | $1.00 per million requests |

Expected total: a few cents a month at most.

## Deploy

One-time, on the Neo:

1. Create an access key for your AWS account (console: IAM -> your user
   -> security credentials). Never paste it into chat.
2. `aws configure` on the Neo, region `us-west-2`.
3. `./deploy.sh` - builds the Lambda package, deploys the stack,
   activates the SES receipt rule set, prints the DNS records to add.
4. At your registrar add, for your album domain: the MX record and the
   three DKIM CNAMEs from the stack outputs. DNS stays at your registrar;
   any apex records (for example a VPN endpoint) are untouched - MX and
   A records are independent.
5. SES starts in the sandbox: replies only reach verified addresses.
   Verify the family addresses in the SES console, or request
   production access (free, one form) to reply to anyone.

## Notes / known v1 limits

- SES receiving exists only in some regions; the whole stack lives in
  the SES region (us-west-2) for that reason.
- The album address lives on its own subdomain (for example
  fridge@album.example.com). MX goes on that subdomain, so apex mail
  is unaffected.
- Removed photos sit in `trash/` in the bucket; `restore` works while
  they are there. A lifecycle rule to purge trash after 7 days is a
  TODO in the template.
- The image pipeline runs in Lambda on purpose: a conversion can take
  as long as it takes, billed per millisecond. No CPU-capped tier.
