import React, { Suspense } from "react";
import type { Metadata, Viewport } from "next";
import dynamic from "next/dynamic";
import { Inter, JetBrains_Mono } from "next/font/google";
import TopographicBackground from "@/components/TopographicBackground";
import SessionUnlockGate from "@/components/SessionUnlockGate";
import "./globals.css";

const GlobalCopilotHost = dynamic(() => import("@/components/GlobalCopilotHost"), { ssr: false });
const SystemLogsDrawer = dynamic(() => import("@/components/SystemLogsDrawer"), { ssr: false });

const inter = Inter({
  subsets: ["latin"],
  variable: "--font-inter",
  display: "swap",
});

const jetbrainsMono = JetBrains_Mono({
  subsets: ["latin"],
  variable: "--font-jetbrains-mono",
  display: "swap",
  weight: ["400", "500", "600", "700", "800"],
});

export const metadata: Metadata = {
  title: "Market Intelligence Lab — Quantitative Terminal",
  description:
    "High-performance quantitative market research and equity attribution terminal. Local-first SQLite, multi-factor quality-momentum, GARCH forecasting.",
  manifest: "/manifest.webmanifest",
  icons: {
    icon: "/icons/icon-192x192.png",
    apple: "/icons/apple-touch-icon.png",
  },
  appleWebApp: {
    capable: true,
    statusBarStyle: "black-translucent",
    title: "MIL Quant",
  },
  other: {
    "mobile-web-app-capable": "yes",
  },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  maximumScale: 1,
  themeColor: "#040609",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" suppressHydrationWarning className={`dark ${inter.variable} ${jetbrainsMono.variable}`}>
      <body suppressHydrationWarning className="bg-[#040609] text-slate-100 antialiased selection:bg-cyan-500/20 selection:text-cyan-300 min-h-screen relative">
        <TopographicBackground />
        <SessionUnlockGate>
          {children}
          <Suspense fallback={null}>
            <GlobalCopilotHost />
            <SystemLogsDrawer />
          </Suspense>
        </SessionUnlockGate>
      </body>
    </html>
  );
}
