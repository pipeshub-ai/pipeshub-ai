'use client'

import { IconFontScript } from '@/app/components/ui/icon-font-script';
import '@/app/components/ui/shimmer-clock';
import '@/app/components/ui/surface-morph';
import { LoaderMark } from '@/app/components/ui/loader-mark';
import React, { Suspense, useEffect, useLayoutEffect, useRef, useState } from "react"
import { usePathname } from "next/navigation"
import { Flex, Box } from "@radix-ui/themes"
import { ThemeProvider, ThemeScript } from "../components/theme-provider"
import { SWRConfig } from "swr"
import { axiosFetcher } from "@/lib/api"
import { UploadProgressTracker } from "../components/upload-progress-tracker"
import { SetupRequiredCard } from "./components/setup-required-card"
import { SetupPanel } from "./components/setup-panel"
import { ToastContainer } from "../components/feedback"
import { I18nextProvider } from 'react-i18next'
import i18n from '@/lib/i18n/config'
import { useLanguageStore } from '@/lib/store/language-store'
import { UserProfileInitializer } from './components/user-profile-initializer'
import { OrgProfileInitializer } from './components/org-profile-initializer'
import { ElectronLocalSyncBootstrap } from './components/electron-local-sync-bootstrap'
import { UserBackgroundSurvey } from "./components/surveys/user-background"
import { OnboardingTour } from "./components/tours/onboarding"
import { GettingStartedGuide } from "./components/getting-started/guide"
import { useAppliedSidebarWidth } from "@/lib/store/sidebar-width-store"
import { AuthGuard } from '@/app/components/ui/auth-guard'
import { HealthGate } from '@/app/components/ui/health-gate'
import { LicenseBanners } from '@/app/components/license-notices/license-banners'
import { UpdateBanner } from '@/app/components/update-notice/update-banner'
import { AuthHydrator } from '@/lib/store/auth-hydrator'
import { OrgUrlCleaner } from '@/lib/navigation'
import { useUserStore, selectNeedsFullName } from '@/lib/store/user-store'
import { FullNameDialog } from './components/full-name-dialog'
import { AppLayoutExtras, BrandProvider } from '@/config'
import { ServerUrlGuard } from '@/app/components/electron/server-url-setup'
import { NotificationProvider } from './notifications/websocket-manager'
import { NotificationsPanel } from './notifications/panel'
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button'
import { useNavHidden } from '@/app/components/sidebar/use-nav-hidden'
import { SIDEBAR_WIDTH } from "@/app/components/sidebar/constants"
import { MobileMenuButton } from './components/mobile-menu-button'
import { useInboxLive } from '@/lib/harness-jobs/use-inbox-live'
import ChatSidebar from './chat/sidebar'
import { isChatRailPath } from './chat/sidebar/chat-rail-routes'
import { LostScriptWatch, RouteLoadingCover, SidebarSlot } from './components/route-loading'
import { pageOpens } from '@/lib/utils/page-opening'

// Before anything in the app mounts, so what its first screen does not show waits (`whenPageSettled`).
pageOpens()

// Extra pixels beyond sidebarWidth needed to accommodate the "More Chats"
// secondary panel that SidebarBase adds when open (it widens the cluster).
// If the secondary panel ever grows, update this constant.
const SIDEBAR_SECONDARY_PANEL_EXTRA_PX = SIDEBAR_WIDTH;

export default function RootLayout({
  children,
  sidebar,
}: {
  children: React.ReactNode
  sidebar: React.ReactNode
}) {
  const [mounted, setMounted] = useState(false)
  const language = useLanguageStore((state) => state.language)

  // Set mounted flag and sync i18n after hydration
  useEffect(() => {
    setMounted(true)
    if (language) {
      import('@/lib/i18n/config').then((module) => {
        module.default.changeLanguage(language);
      });
    }
  }, [language])

  useEffect(() => {
    document.title = "Pipeshub AI"
  }, [])

  const currentLang = mounted ? language : 'en'

  // Auth enforcement: the <AuthGuard> component below handles the initial
  // auth check and redirects unauthenticated users to /login.
  // The axios interceptor in lib/api/axios-instance.ts also handles session
  // expiry at runtime: any 401 triggers a token refresh attempt; on failure
  // it calls logoutAndRedirect() which clears auth state and sends the user
  // to /login.
  return (
    <html lang={currentLang} suppressHydrationWarning>
      <head>
        <ThemeScript />
        <IconFontScript />
        <LostScriptWatch />
      </head>
      <body style={{ backgroundColor: 'var(--surface-raised)' }}>
        {/* In the page's first HTML, before any script runs: the page loader, already moving, so a reload never
            shows a blank screen. The app's loading screen takes its place on the first render, on the same clock. */}
        {!mounted && (
          <div
            aria-hidden
            style={{
              position: 'fixed',
              inset: 0,
              zIndex: 'var(--z-toast)',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              backgroundColor: 'var(--surface-raised)',
            }}
          >
            <LoaderMark size={64} />
          </div>
        )}
        <I18nextProvider i18n={i18n}>
          <BrandProvider>
            <ThemeProvider>
            <AuthHydrator />
            <Suspense fallback={null}>
              <OrgUrlCleaner />
            </Suspense>
            <ServerUrlGuard>
              <AuthGuard>
                <HealthGate>
                  <AppLayout sidebar={sidebar}>
                    {children}
                  </AppLayout>
                </HealthGate>
              </AuthGuard>
            </ServerUrlGuard>
            {/* ToastContainer must live outside HealthGate so toasts render
                during the blocking health-check loading screen too. */}
            <ToastContainer />
          </ThemeProvider>
          </BrandProvider>
        </I18nextProvider>
      </body>
    </html>
  )
}

// Main app shell — auth is gated by <AuthGuard> (redirects to /login if not authenticated),
// with runtime session expiry handled by the axios interceptor (401 → refresh → redirect to login)
function AppLayout({
  children,
  sidebar,
}: {
  children: React.ReactNode
  sidebar: React.ReactNode
}) {
  const sidebarWidth = useAppliedSidebarWidth()
  const navHidden = useNavHidden()
  // One chat rail for every page that shows it, kept here rather than in each page's sidebar slot, which would
  // build it again on every move between those pages.
  const pathname = usePathname()
  const chatRail = isChatRailPath(pathname)

  // Each page fades in as it takes the last one's place. The class is restarted rather than the box keyed by path,
  // which would throw away the layouts that stay, and it only fades: a moved box would shift the page's fixed panels.
  const mainScroll = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const box = mainScroll.current
    if (!box) return
    box.classList.remove('enter-fade')
    void box.offsetWidth
    box.classList.add('enter-fade')
  }, [pathname])

  // ── Full-name guard ────────────────────────────────────────────────────────
  const showFullNameDialog = useUserStore(selectNeedsFullName)
  const updateProfile = useUserStore((s) => s.updateProfile)

  const handleFullNameSuccess = (savedFullName: string) => {
    updateProfile({ fullName: savedFullName })
  }
  // ──────────────────────────────────────────────────────────────────────────

  // The Needs you count for the badge, the menu dot and the Jobs page; after NotificationProvider opens its socket.
  useInboxLive()

  return (
    <SWRConfig
      value={{
        fetcher: axiosFetcher,
        // apiClient owns sign-out. A 401 that reaches a hook came back after a successful refresh: a retry cannot fix it and costs a refresh.
        shouldRetryOnError: (error) => error?.statusCode !== 401,
      }}
    >
      <NotificationProvider />
      <NotificationsPanel />
      {/* Hydrates user profile (name, email, isAdmin, avatar) once auth is ready */}
      <UserProfileInitializer />
      <OrgProfileInitializer />
      {/* Desktop-only: brings up Local FS watchers already known to the
          Electron journal as soon as auth is ready, without requiring the
          user to open the connectors page first. */}
      <ElectronLocalSyncBootstrap />
      <Flex
        className="viewport-height"
        style={{
          width: '100%',
          overflow: 'hidden',
          backgroundColor: 'var(--surface-raised)',
        }}
      >
        {/* Sidebar slot — on desktop renders inline with a collapsible animation;
            on mobile the sidebar component itself renders as a fixed overlay
            (controlled via useMobileSidebarStore). */}
        {/* Sidebar wrapper — animates to 0 on desktop collapse so the main
            content fills the full viewport. The toggle to restore it lives
            inside the main content area (not fixed here) to avoid overlapping
            page headers. max-width is used so the secondary-panel cluster
            (More Chats) which SidebarBase widens is not clipped. */}
        <Box
          key="app-sidebar-slot"
          data-ph-sidebar-slot=""
          style={{
            maxWidth: navHidden
              ? 0
              : `${sidebarWidth + SIDEBAR_SECONDARY_PANEL_EXTRA_PX}px`,
            // Visible while open so the floating secondary panel ("More ...") is not clipped
            overflow: navHidden ? 'hidden' : 'visible',
            visibility: navHidden ? 'hidden' : 'visible',
            opacity: navHidden ? 0 : 1,
            flexShrink: 0,
            // Opening takes a surface's time; closing is quicker and fades the
            // contents so they read as gone before the gap has closed. Both are
            // 0ms under reduced motion (the motion roles zero out).
            transition: navHidden
              ? 'max-width var(--motion-control) var(--motion-ease), opacity var(--motion-control) var(--motion-ease), visibility 0s linear var(--motion-control)'
              : 'max-width var(--motion-surface) var(--motion-ease), opacity var(--motion-surface) var(--motion-ease)',
            position: 'relative',
            // Must be an explicit height so the SidebarBase's height:'100%'
            // chain resolves correctly (this Box is a flex child of the outer
            // 100vh Flex, so align-self:stretch already makes it full-height;
            // the explicit value ensures children can inherit it).
            height: '100%',
          }}
        >
          {chatRail ? (
            <Suspense>
              <ChatSidebar />
            </Suspense>
          ) : (
            <SidebarSlot>{sidebar}</SidebarSlot>
          )}
        </Box>

        {/* Main content area — zIndex: 0 creates a stacking context so
            page-internal z-indexes don't compete with the sidebar's
            secondary panel (zIndex: 10 in root context). position: relative
            also bounds the page-change loader to this column. */}
        <Flex
          key="app-main-column"
          direction="column"
          data-main-content
          style={{ flex: 1, overflow: 'hidden', zIndex: 0, position: 'relative' }}
        >
          {/* Desktop fallback to restore a collapsed sidebar on routes whose page
              does not render its own SidebarExpandButton — otherwise the user
              is stranded with no nav until a reload. */}
          <SidebarExpandButton placement="shell" />
          {/* Mobile hamburger — fixed top-left, only on routes with a mobile sidebar. */}
          <MobileMenuButton key="app-mobile-menu-anchor" />
          <LicenseBanners key="license-banners" />
          <UpdateBanner key="update-banner" />
          <Box
            key="app-main-scroll"
            ref={mainScroll}
            data-app-main-scroll
            style={{ flex: 1, overflowY: 'auto', overflowX: 'hidden' }}
          >
            {children}
          </Box>
          {/* The page-change loader, over this column only: the sidebar stays on screen while a page loads. */}
          <RouteLoadingCover key="app-route-loading-cover" />
        </Flex>

        <UploadProgressTracker key="upload-progress-tracker" />
        {/* What a refused action needs when no chat composer is on screen to show it. */}
        <SetupRequiredCard key="setup-required-card" floating />
        <SetupPanel key="setup-panel" />
        {/* Full-name guard — blocks access until the user sets their full name */}
        <FullNameDialog
          key="full-name-dialog"
          open={showFullNameDialog}
          onSuccess={handleFullNameSuccess}
        />
        <AppLayoutExtras key="app-layout-extras" />
        {/* User background survey — shown once after login/onboarding */}
        <UserBackgroundSurvey key="user-background-survey" />
        <GettingStartedGuide key="getting-started-guide" />
        {/* Onboarding tour card — bottom-left corner, guides new users through first steps.
             Currently gated by the NEXT_PUBLIC_ONBOARDING_TOUR_ACTIVE env var.
             TODO: replace the env-var flag with an API call (similar to the onboarding flow above):
               1. Call getTourStatus() on mount.
               2. Mount <OnboardingTour /> when the response status is 'active' or 'completed'.
               3. Omit it entirely when status is 'hidden' (user has dismissed). */}
        {process.env.NEXT_PUBLIC_ONBOARDING_TOUR_ACTIVE === 'true' ? (
          <OnboardingTour key="onboarding-tour" />
        ) : null}
      </Flex>
    </SWRConfig>
  )
}
