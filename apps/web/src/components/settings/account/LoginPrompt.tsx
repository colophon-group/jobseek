"use client";

import { Trans, useLingui } from "@lingui/react/macro";
import { Button } from "@/components/ui/Button";
import { useLocalePath } from "@/lib/useLocalePath";
import { withAuthReturnPath } from "@/lib/auth-return";

export function LoginPrompt({ section }: { section: "account" | "email" }) {
  const { t } = useLingui();
  const lp = useLocalePath();

  return (
    <div className="flex flex-col items-center gap-4 py-12 text-center">
      <p className="text-muted">
        {section === "email" ? (
          <Trans id="settings.email.loginRequired" comment="Message when user must log in to manage email settings">
            Please log in to manage your email settings.
          </Trans>
        ) : (
          <Trans id="settings.account.loginRequired" comment="Message when user must log in to see account settings">
            Please log in to manage your account settings.
          </Trans>
        )}
      </p>
      <Button href={withAuthReturnPath(lp("/sign-in"), lp(`/settings/${section}`))} variant="primary" size="md">
        {t({ id: "common.auth.login", comment: "Login button label", message: "Log in" })}
      </Button>
    </div>
  );
}
