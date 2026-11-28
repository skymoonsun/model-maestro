import { NextResponse } from 'next/server';
import { cookies } from 'next/headers';

const SESSION_COOKIE = 'admin_session';
const ROLE_COOKIE = 'session_role';
const BACKEND_URL = process.env.BACKEND_URL || 'http://localhost:8000';

type SignedIn = { token: string; role: 'admin' | 'user'; username: string; expires_in: number };

async function post(path: string, body: unknown) {
    const res = await fetch(`${BACKEND_URL}${path}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    return { res, data: await res.json().catch(() => ({})) };
}

/**
 * Sign in with a username and password, or with a token.
 *
 * A token is tried as a user's API key first (which gives a user session),
 * then as the gateway's static admin token. The answer carries the token the
 * browser sends from then on, and the role that decides which pages it shows.
 */
export async function POST(request: Request) {
    try {
        const { username, password, token } = await request.json();
        let signedIn: SignedIn | null = null;
        let failure = { status: 401, error: 'Invalid credentials' };

        if (token) {
            const asKey = await post('/auth/login', { token: String(token) });
            if (asKey.res.ok) {
                signedIn = asKey.data as SignedIn;
            } else {
                failure = { status: asKey.res.status, error: asKey.data.detail || failure.error };
                const asAdmin = await fetch(`${BACKEND_URL}/admin/session`, {
                    headers: { Authorization: `Bearer ${String(token)}` },
                });
                if (asAdmin.ok) {
                    signedIn = { token: String(token), role: 'admin', username: 'admin', expires_in: 7 * 24 * 3600 };
                }
            }
        } else {
            const withPassword = await post('/auth/login', {
                username: String(username || ''), password: String(password || ''),
            });
            if (withPassword.res.ok) signedIn = withPassword.data as SignedIn;
            else failure = { status: withPassword.res.status, error: withPassword.data.detail || failure.error };
        }

        if (!signedIn?.token) {
            return NextResponse.json({ success: false, error: failure.error }, { status: failure.status });
        }

        const cookieStore = await cookies();
        const options = {
            httpOnly: true,
            secure: process.env.NODE_ENV === 'production',
            sameSite: 'lax' as const,
            maxAge: Math.max(Math.floor(signedIn.expires_in || 0), 60),
            path: '/',
        };
        // The cookies only steer redirects; every request is authorized by the backend.
        cookieStore.set(SESSION_COOKIE, '1', options);
        cookieStore.set(ROLE_COOKIE, signedIn.role === 'admin' ? 'admin' : 'user', options);

        return NextResponse.json({
            success: true, token: signedIn.token, role: signedIn.role, username: signedIn.username,
        });
    } catch {
        return NextResponse.json({ success: false, error: 'Invalid request' }, { status: 400 });
    }
}
