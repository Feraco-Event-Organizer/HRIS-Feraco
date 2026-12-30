import { Metadata } from 'next';
import { Suspense } from 'react';
import { ResetPasswordForm } from '@/components/auth/reset-password-form';

export const metadata: Metadata = {
  title: 'Buat password baru',
  description: 'Atur password baru akun HRIS.',
  // The URL carries the one-time token: never leak it in a Referer header.
  referrer: 'no-referrer',
  robots: { index: false, follow: false }
};

export default function ResetPasswordPage() {
  return (
    <main className='bg-background flex min-h-screen flex-col items-center justify-center p-4'>
      <Suspense>
        <ResetPasswordForm />
      </Suspense>
    </main>
  );
}
