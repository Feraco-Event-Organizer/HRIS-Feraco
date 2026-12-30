'use client';

import { useState } from 'react';
import Link from 'next/link';
import { requestPasswordReset } from '@/lib/auth/auth-client';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Icons } from '@/components/icons';

export function ForgotPasswordForm() {
  const [email, setEmail] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [sentMessage, setSentMessage] = useState('');
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError('');
    setSubmitting(true);
    try {
      setSentMessage(await requestPasswordReset(email.trim()));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Gagal mengirim permintaan. Coba lagi.');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} className='w-full max-w-sm space-y-4'>
      <div className='space-y-2 text-center'>
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src='/logo.webp' alt='Logo HRIS' width={64} height={64} className='mx-auto h-16 w-16 object-contain' />
        <h1 className='text-2xl font-semibold tracking-tight'>Lupa password</h1>
        <p className='text-muted-foreground text-sm'>
          Masukkan email akun HRIS Anda. Kami kirim link untuk membuat password baru.
        </p>
      </div>

      {sentMessage ? (
        <Alert>
          <Icons.circleCheck className='h-4 w-4' />
          <AlertDescription>{sentMessage}</AlertDescription>
        </Alert>
      ) : (
        <>
          {error && (
            <Alert variant='destructive'>
              <Icons.alertCircle className='h-4 w-4' />
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
          <div className='space-y-2'>
            <Label htmlFor='reset-email'>Email</Label>
            <Input
              id='reset-email'
              name='email'
              type='email'
              autoComplete='username'
              placeholder='name@company.com'
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              disabled={submitting}
              required
            />
          </div>
          <Button type='submit' className='w-full' disabled={submitting}>
            {submitting && <Icons.spinner className='mr-2 h-4 w-4 animate-spin' />}
            Kirim link reset
          </Button>
        </>
      )}

      <p className='text-center text-sm'>
        <Link href='/login' className='text-muted-foreground hover:text-foreground underline underline-offset-4'>
          Kembali ke halaman login
        </Link>
      </p>
    </form>
  );
}
