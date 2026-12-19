import "./globals.css";
import Link from "next/link";
import type { ReactNode } from "react";

export const metadata = { title: "Incident Response Platform" };

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <nav className="nav">
          <span className="brand">Incident Response Platform</span>
          <Link href="/">Incidents</Link>
          <Link href="/services">Service health</Link>
          <Link href="/runbooks">Runbooks</Link>
          <span className="muted small" style={{ marginLeft: "auto" }}>
            demo environment, read-only investigation
          </span>
        </nav>
        <main className="container">{children}</main>
      </body>
    </html>
  );
}
