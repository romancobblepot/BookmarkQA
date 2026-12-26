# Deploy from GitHub: the steps you do (crawler_architecture.md 11.259, 11.260)

The workflow `.github/workflows/deploy.yml` starts by itself on a push to `main` that changes `src/`, `crawler/`, `docker/`, `deploy/`, `pyproject.toml` or `uv.lock` (all three images), and from the Run workflow button (one image, or a rollback). It needs an AWS role it can take for a few minutes at a time. You make it once in the console (about 10 minutes). No key or password is stored in GitHub.

## C1. Let AWS trust GitHub's logins
IAM → Identity providers → **Add provider** → OpenID Connect.
- Provider URL: `https://token.actions.githubusercontent.com`
- Audience: `sts.amazonaws.com`
- Add provider. (If a provider with this URL is already in the list, skip C1.)

## C2. The role
IAM → Roles → **Create role** → Trusted entity type: **Custom trust policy**.
- Paste the whole content of `deploy/iam/github-oidc-trust-policy.json` (it names this repo, `romancobblepot/BookmarkQA`, and its `main` branch only).
- Next. Add no managed policy. Next.
- Role name: `bookmark-github-deployer`. Create role.

## C3. What the role may do
Open the role → Permissions → Add permissions → **Create inline policy** → JSON tab.
- Paste the whole content of `deploy/iam/github-deployer-policy.json` (push to the three ECR repositories, register task definitions, update the four services, hand five named roles to ECS and nothing else).
- Name: `GithubDeployerPolicy`. Create policy.

## C4. First run (a small one)
1. Push the workflow files to GitHub (they are in the repo; `main` must have `deploy.yml`).
2. GitHub → your repo → **Actions** → left list **deploy** → **Run workflow**: branch `main`, images **`ingest-api`**, existing_tag empty → Run.
3. It runs the tests (about 3 minutes), builds the image on an ARM64 runner, pushes it, updates the `ingest-api` service and checks `https://api.bookmarkqa.com/health`. The run's summary page lists the image tag and the new task definition.
4. Tell me how it ended. If it is green, run it again with images **`all`**.

## C5. Afterwards (only once one run is green)
- IAM → Users → `bookmark-deployer` → Security credentials → the access key → **Deactivate** (do not delete it yet).
- Remove the inline policy for reading ECR scan results from that user (`EcrScanReadOnlyForDeployer`, or the other name you used).
- From then on the `! aws ...` commands of this project stop working. Scan results can be read in the console, ECR → the repository → the image.

## Roll back
Actions → deploy → Run workflow → images as needed, **existing_tag** = an older image tag that is still in ECR (for example `2026-12-27-9`). No tests, no build: it registers the task definitions with that tag and updates the services.

## If something fails
- "Not authorized to perform sts:AssumeRoleWithWebIdentity": the role's trust policy does not match what GitHub sends. Tell me the exact message and I will fix the policy.
- "No runner matching the label ubuntu-24.04-arm" or a billing message: ARM64 runners are not available on this plan; tell me, the alternative is building on your Mac as today.
- The run ends red on "Wait until the services are stable": the new tasks did not start. The old tasks keep running (ECS does not stop them first); the service events in the console say why.
