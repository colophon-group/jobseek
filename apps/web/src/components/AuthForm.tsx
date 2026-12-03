"use client";

import { useState, useSyncExternalStore } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Trans } from "@lingui/react/macro";
import { useLingui } from "@lingui/react/macro";
import { authClient } from "@/lib/auth-client";
import { useLocalePath } from "@/lib/useLocalePath";
import { getPreferences, updatePreferences } from "@/lib/actions/preferences";
import { localPrefs } from "@/lib/preference-timestamps";
import { usernameFromEmail } from "@/lib/username";
import { Button } from "@/components/ui/Button";
import { FormField } from "@/components/ui/FormField";
import { ErrorAlert } from "@/components/ui/ErrorAlert";
import { OAuthButtons } from "@/components/ui/OAuthButtons";
import { ProductNewsCheckbox } from "@/components/product-news/ProductNewsCheckbox";
import { PRODUCT_NEWS_CONSENT_VERSION } from "@/lib/product-news/policy";
import {
  localizeAuthReturnPath,
  normalizeAuthReturnPath,
  withAuthReturnPath,
} from "@/lib/auth-return";

type AuthFormProps = {
  mode: "sign-in" | "sign-up";
};

const subscribeToHydration = () => () => {};
const getHydrationSnapshot = () => true;
const getServerHydrationSnapshot = () => false;

export function AuthForm({ mode }: AuthFormProps) {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { t, i18n } = useLingui();
  const lp = useLocalePath();
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [fieldErrors, setFieldErrors] = useState<{ name?: string; email?: string; password?: string }>({});
  const [loading, setLoading] = useState(false);
  const [productNews, setProductNews] = useState(false);
  // Submission requires the client handler. Before hydration the browser
  // would use the form's default navigation and discard the return path.
  const isHydrated = useSyncExternalStore(subscribeToHydration, getHydrationSnapshot, getServerHydrationSnapshot);

  const isSignUp = mode === "sign-up";
  const requestedReturnPath = normalizeAuthReturnPath(searchParams.get("next"));
  const dashboardUrl = requestedReturnPath ?? lp("/explore");
  const signInUrl = withAuthReturnPath(lp("/sign-in"), requestedReturnPath);
  const signUpUrl = withAuthReturnPath(lp("/sign-up"), requestedReturnPath);

  function goToCheckEmail() {
    sessionStorage.setItem("verify-email", email);
    router.push(withAuthReturnPath(lp("/check-email"), requestedReturnPath));
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError("");
    setFieldErrors({});

    // Client-side validation
    if (!email || !password || (isSignUp && !name)) {
      const message = t({
        id: "auth.error.fieldsRequired",
        comment: "Error when required fields are empty",
        message: "Please fill in all fields",
      });
      setFieldErrors({
        name: isSignUp && !name ? message : undefined,
        email: !email ? message : undefined,
        password: !password ? message : undefined,
      });
      setError(message);
      return;
    }

    setLoading(true);

    if (isSignUp) {
      const signup = {
        name,
        email,
        password,
        username: usernameFromEmail(email),
        callbackURL: dashboardUrl,
        productNews,
        productNewsLocale: i18n.locale,
        productNewsConsentVersion: PRODUCT_NEWS_CONSENT_VERSION,
      };
      const { error } = await authClient.signUp.email(signup);
      if (error) {
        setFieldErrors({});
        setError(error.message ?? t({
          id: "auth.signUp.error.generic",
          comment: "Generic sign-up error fallback",
          message: "Sign-up failed",
        }));
        setLoading(false);
        return;
      }
      goToCheckEmail();
    } else {
      const isUsername = !email.includes("@");
      const { error } = isUsername
        ? await authClient.signIn.username({
            username: email,
            password,
          })
        : await authClient.signIn.email({
            email,
            password,
            callbackURL: dashboardUrl,
          });
      if (error) {
        if (error.status === 403 && error.code === "EMAIL_NOT_VERIFIED") {
          goToCheckEmail();
          return;
        }
        setFieldErrors({});
        setError(error.message ?? t({
          id: "auth.signIn.error.generic",
          comment: "Generic sign-in error fallback",
          message: "Sign-in failed",
        }));
        setLoading(false);
        return;
      }
      const prefs = await getPreferences();
      if (prefs) {
        // Sync theme: compare timestamps
        const localThemeTs = localPrefs.themeTimestamp.get();
        const dbThemeTs = prefs.themeUpdatedAt?.toISOString() ?? null;
        if (localThemeTs && dbThemeTs && new Date(localThemeTs) > new Date(dbThemeTs)) {
          // Local theme is newer — will be synced by PreferencesInitializer
        } else if (dbThemeTs) {
          localPrefs.themeTimestamp.set(dbThemeTs);
        }

        // Resolve locale: compare timestamps
        const localLocaleTs = localPrefs.localeTimestamp.get();
        const dbLocaleTs = prefs.localeUpdatedAt?.toISOString() ?? null;
        let targetLocale: string = prefs.locale;
        if (localLocaleTs && dbLocaleTs && new Date(localLocaleTs) > new Date(dbLocaleTs)) {
          // Local locale is newer — sync to DB
          const localLocale = localPrefs.locale.get();
          if (localLocale) {
            targetLocale = localLocale;
            void updatePreferences({ locale: localLocale as "en" | "de" | "fr" | "it", localeUpdatedAt: localLocaleTs });
          }
        } else {
          // DB wins — save DB timestamps locally
          if (dbLocaleTs) localPrefs.localeTimestamp.set(dbLocaleTs);
          localPrefs.locale.set(prefs.locale);
        }

        if (targetLocale && !dashboardUrl.startsWith(`/${targetLocale}/`)) {
          router.push(
            requestedReturnPath
              ? localizeAuthReturnPath(requestedReturnPath, targetLocale)
              : `/${targetLocale}/explore`,
          );
        } else {
          router.push(dashboardUrl);
        }
      } else {
        router.push(dashboardUrl);
      }
    }
  }

  async function handleOAuth(provider: "github" | "google" | "linkedin") {
    await authClient.signIn.social({
      provider,
      callbackURL: dashboardUrl,
    });
  }

  return (
    <>
      <h1 className="text-center text-xl font-bold">
        {isSignUp
          ? <Trans id="auth.signUp.title" comment="Sign-up page heading">Create an account</Trans>
          : <Trans id="auth.signIn.title" comment="Sign-in page heading">Sign in</Trans>}
      </h1>
      <p className="mb-6 text-center text-sm text-muted">
        {isSignUp
          ? <Trans id="auth.signUp.subtitle" comment="Sign-up page subtitle">Get started with Job Seek</Trans>
          : <Trans id="auth.signIn.subtitle" comment="Sign-in page subtitle">Welcome back</Trans>}
      </p>

      <ErrorAlert message={error} focusOnRender />

      <form onSubmit={handleSubmit} noValidate>
        {isSignUp && (
          <FormField
            label={t({ id: "auth.field.name", comment: "Name input label", message: "Name" })}
            required
            disabled={!isHydrated}
            autoComplete="name"
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              setFieldErrors((current) => ({ ...current, name: undefined }));
            }}
            className="mb-4"
            error={fieldErrors.name}
          />
        )}
        <FormField
          label={isSignUp
            ? t({ id: "auth.field.email", comment: "Email input label", message: "Email" })
            : t({ id: "auth.field.emailOrUsername", comment: "Email or username input label for sign-in", message: "Email or username" })}
          type={isSignUp ? "email" : "text"}
          required
          disabled={!isHydrated}
          autoComplete={isSignUp ? "email" : "username"}
          value={email}
          onChange={(e) => {
            setEmail(e.target.value);
            setFieldErrors((current) => ({ ...current, email: undefined }));
          }}
          className="mb-4"
          error={fieldErrors.email}
        />
        <FormField
          label={t({ id: "auth.field.password", comment: "Password input label", message: "Password" })}
          type="password"
          required
          disabled={!isHydrated}
          autoComplete={isSignUp ? "new-password" : "current-password"}
          value={password}
          onChange={(e) => {
            setPassword(e.target.value);
            setFieldErrors((current) => ({ ...current, password: undefined }));
          }}
          className={isSignUp ? "mb-6" : "mb-2"}
          error={fieldErrors.password}
        />
        {!isSignUp && (
          <div className="mb-6 text-right">
            <Link href={lp("/forgot-password")} prefetch={false} className="text-sm text-muted hover:text-foreground transition-colors">
              <Trans id="auth.signIn.forgotPassword" comment="Forgot password link on sign-in page">Forgot password?</Trans>
            </Link>
          </div>
        )}
        {isSignUp && <div className="mb-6"><ProductNewsCheckbox checked={productNews} disabled={loading || !isHydrated} onChange={setProductNews} /></div>}
        <Button type="submit" disabled={loading || !isHydrated} className="w-full">
          {isSignUp
            ? (loading
                ? t({ id: "auth.signUp.button.loading", comment: "Sign-up button while loading", message: "Creating account..." })
                : t({ id: "auth.signUp.button.submit", comment: "Sign-up submit button", message: "Sign up" }))
            : (loading
                ? t({ id: "auth.signIn.button.loading", comment: "Sign-in button while loading", message: "Signing in..." })
                : t({ id: "auth.signIn.button.submit", comment: "Sign-in submit button", message: "Sign in" }))}
        </Button>
      </form>

      <OAuthButtons onOAuth={handleOAuth} />
      {isSignUp && <p className="mt-3 text-center text-xs text-muted"><Trans id="auth.signUp.socialProductNews" comment="Social signup does not inherit the email form's marketing checkbox">Signing up with a social account? You can enable product news in Settings after signing in.</Trans></p>}

      <p className="mt-6 text-center text-sm">
        {isSignUp ? (
          <Trans id="auth.signUp.hasAccount" comment="Link to sign-in page from sign-up">
            Already have an account?{" "}
            <Link href={signInUrl} prefetch={false} className="font-semibold transition-colors hover:text-muted">
              Sign in
            </Link>
          </Trans>
        ) : (
          <Trans id="auth.signIn.noAccount" comment="Link to sign-up page from sign-in">
            Don&apos;t have an account?{" "}
            <Link href={signUpUrl} prefetch={false} className="font-semibold transition-colors hover:text-muted">
              Sign up
            </Link>
          </Trans>
        )}
      </p>
    </>
  );
}
