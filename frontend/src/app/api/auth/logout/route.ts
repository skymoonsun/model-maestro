import { NextResponse } from 'next/server';
import { cookies } from 'next/headers';

const BACKEND_URL = process.env.BACKEND_URL || 'http://localhost:8000';

/** Sign out: end the account's sessions on the gateway (when a session token is sent) and drop the cookies. */
export async function POST(request: Request) {
    const authorization = request.headers.get('authorization');
    if (authorization) {
        try {
            await fetch(`${BACKEND_URL}/auth/logout`, { method: 'POST', headers: { Authorization: authorization } });
        } catch {
            // the cookies are dropped either way
        }
    }
    const cookieStore = await cookies();
    cookieStore.delete('admin_session');
    cookieStore.delete('session_role');
    return NextResponse.json({ success: true });
}
