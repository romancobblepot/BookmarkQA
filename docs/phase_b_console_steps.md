# Phase B: what to do in the AWS console after the deploy (11.279, 11.280)

The new query-service image (chat titles, pinned chats, `GET /usage`) is deployed with the Deploy button: Actions > Deploy > Run workflow, `images: query`
(tests run first; the workflow waits until the service is stable and checks that a made-up token gets 401).

## One console step: let the load balancer pass `/usage`

The load balancer sends only paths it knows; any other path is a 404 from the load balancer itself. Without this rule `GET /usage` is a 404 and nothing else breaks.

1. EC2 > Load Balancers > `bookmark-alb` > Listeners and rules > the **HTTPS:443** listener > **Manage rules** > **Add rule**.
2. Name: `usage`. Condition: **Path** is `/usage` (exactly, no star). Action: **Forward to target group** `query-tg`. Choose a free priority (next to the `/files` rule).
3. Save. Nothing to change on the HTTP:80 listener (it redirects to HTTPS) or on the WAF (it needs only a `Bearer` header, which the web app sends).

## Check (after the rule)

With a made-up token the answer must be **401** with `server: server` (not a 404 from `awselb/2.0`):

    curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer not-a-real-token" https://api.bookmarkqa.com/usage

IAM needs no change: the query service already reads `bookmark-limits` (it charges it on every chat turn), and `/usage` only reads.
