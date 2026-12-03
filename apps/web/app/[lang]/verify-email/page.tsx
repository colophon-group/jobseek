"use client";

import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import { Trans } from "@lingui/react/macro";
import { useLingui } from "@lingui/react/macro";
import { authClient } from "@/lib/auth-client";
import { useLocalePath } from "@/lib/useLocalePath";
import { normalizeAuthReturnPath, withAuthReturnPath } from "@/lib/auth-return";
import { AuthShell } from "@/components/AuthShell";
import { Button } from "@/components/ui/Button";
import { ErrorAlert } from "@/components/ui/ErrorAlert";
import { CircleCheck } from "lucide-react";

export default function VerifyEmailPage() {
  const searchParams = useSearchParams();
  const { t } = useLingui();
  const lp = useLocalePath();
  const token = searchParams.get("token");
  const requestedReturnPath = normalizeAuthReturnPath(searchParams.get("next"));
  const [status, setStatus] = useState<"loading" | "success" | "error">("loading");
  const [error, setError] = useState("");
  const calledRef = useRef(false);

  useEffect(() => {
    if (calledRef.current) return;

    if (!token) {
      setStatus("error");
      setError(t({ id: "auth.verify.error.invalidLink", comment: "Error when verification link has no token", message: "Invalid verification link" }));
      return;
    }

    calledRef.current = true;
    authClient.verifyEmail({ query: { token } }).then(({ error }) => {
      if (error) {
        setStatus("error");
        setError(error.message ?? t({ id: "auth.verify.error.generic", comment: "Generic error when email verification fails", message: "Verification failed" }));
      } else {
        setStatus("success");
      }
    });
  }, [token]);

  if (status === "loading") {
    return (
      <AuthShell>
        <div className="text-center">
          <h1 className="text-xl font-bold">
            <Trans id="auth.verify.loading" comment="Shown while verifying email token">
              Verifying your email...
            </Trans>
          </h1>
        </div>
      </AuthShell>
    );
  }

  if (status === "error") {
    return (
      <AuthShell>
        <div className="text-center">
          <h1 className="text-xl font-bold">
            <Trans id="auth.verify.error.title" comment="Heading when email verification fails">
              Verification failed
            </Trans>
          </h1>
          <ErrorAlert message={error} focusOnRender />
          <Button href={withAuthReturnPath(lp("/sign-in"), requestedReturnPath)} prefetch={false} className="mt-4">
            <Trans id="auth.verify.error.backToSignIn" comment="Link back to sign-in after failed verification">
              Back to sign in
            </Trans>
          </Button>
        </div>
      </AuthShell>
    );
  }

  return (
    <AuthShell>
      <div className="text-center">
        <CircleCheck className="mx-auto mb-4 size-10 text-green-500" />
        <h1 className="text-xl font-bold">
          <Trans id="auth.verify.success.title" comment="Heading when email is successfully verified">
            Email verified
          </Trans>
        </h1>
        <p className="mt-2 text-sm text-muted">
          <Trans id="auth.verify.success.description" comment="Description after successful email verification">
            Your email has been verified.
          </Trans>
        </p>
        <Button href={requestedReturnPath ?? lp("/explore")} prefetch={false} className="mt-4">
          <Trans id="auth.verify.success.continue" comment="Button to continue to app after verification">
            Continue
          </Trans>
        </Button>
      </div>
    </AuthShell>
  );
}
