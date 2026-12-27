import { expect } from 'chai'
import {
  normalizeSmtpHost,
  smtpHostForConnecting,
  SMTP_HOST_HAS_CREDENTIALS_MESSAGE,
  SMTP_HOST_INVALID_MESSAGE,
  smtpHostPortMismatchMessage,
} from '../../../../src/modules/mail/utils/smtp-host'

describe('mail/utils/smtp-host', () => {
  describe('normalizeSmtpHost', () => {
    const cleaned: Array<[string, number | undefined, string]> = [
      ['smtp.gmail.com', 587, 'smtp.gmail.com'],
      ['  smtp.gmail.com  ', 587, 'smtp.gmail.com'],
      ['https://smtp.gmail.com/', 587, 'smtp.gmail.com'],
      ['http://smtp.gmail.com', 587, 'smtp.gmail.com'],
      ['HTTPS://Smtp.Gmail.com/', 587, 'smtp.gmail.com'],
      ['smtp.gmail.com/', 587, 'smtp.gmail.com'],
      ['smtp.gmail.com///', 587, 'smtp.gmail.com'],
      ['https://smtp.gmail.com/some/path?x=1#y', 587, 'smtp.gmail.com'],
      ['smtp://smtp.gmail.com', 587, 'smtp.gmail.com'],
      ['smtps://smtp.gmail.com:465', 465, 'smtp.gmail.com'],
      ['submission://smtp.gmail.com', 587, 'smtp.gmail.com'],
      ['smtp.gmail.com:587', 587, 'smtp.gmail.com'],
      ['https://smtp.gmail.com:587/', 587, 'smtp.gmail.com'],
      ['email-smtp.ap-south-1.amazonaws.com', 587, 'email-smtp.ap-south-1.amazonaws.com'],
      ['smtp.gmail.com.', 587, 'smtp.gmail.com.'],
      ['localhost', 25, 'localhost'],
      ['mailpit', 1025, 'mailpit'],
      ['mail_relay.internal', 25, 'mail_relay.internal'],
      ['10.0.0.5', 25, '10.0.0.5'],
      ['http://10.0.0.5:25/', 25, '10.0.0.5'],
      ['::1', 25, '::1'],
      ['2001:db8::25', 25, '2001:db8::25'],
      ['[2001:db8::25]', 25, '2001:db8::25'],
      ['smtp://[2001:db8::25]:25/', 25, '2001:db8::25'],
      ['smtp.gmail.com:587', undefined, 'smtp.gmail.com'],
      ['https://smtp.gmail.com/?next=https://example.com', 587, 'smtp.gmail.com'],
      ['smtp.gmail.com#https://example.com', 587, 'smtp.gmail.com'],
      ['2001:db8::25/', 25, '2001:db8::25'],
      ['smtp://2001:db8::25/', 25, '2001:db8::25'],
    ]
    for (const [raw, port, host] of cleaned) {
      it(`reduces ${JSON.stringify(raw)} (port ${port}) to ${host}`, () => {
        expect(normalizeSmtpHost(raw, port)).to.deep.equal({ host })
      })
    }

    const refused: Array<[string, number | undefined, string]> = [
      ['', 587, SMTP_HOST_INVALID_MESSAGE],
      ['   ', 587, SMTP_HOST_INVALID_MESSAGE],
      ['https://', 587, SMTP_HOST_INVALID_MESSAGE],
      ['/', 587, SMTP_HOST_INVALID_MESSAGE],
      ['smtp gmail.com', 587, SMTP_HOST_INVALID_MESSAGE],
      ['ftp://smtp.gmail.com', 587, SMTP_HOST_INVALID_MESSAGE],
      ['https://https://smtp.gmail.com', 587, SMTP_HOST_INVALID_MESSAGE],
      ['https://ftp://smtp.gmail.com', 587, SMTP_HOST_INVALID_MESSAGE],
      ['ldap://smtp.gmail.com/?x=https://y', 587, SMTP_HOST_INVALID_MESSAGE],
      ['smtp.gmail.com:abc', 587, SMTP_HOST_INVALID_MESSAGE],
      ['smtp.gmail.com:', 587, SMTP_HOST_INVALID_MESSAGE],
      ['smtp.gmail.com:587:1', 587, SMTP_HOST_INVALID_MESSAGE],
      ['-smtp.gmail.com', 587, SMTP_HOST_INVALID_MESSAGE],
      ['smtp..gmail.com', 587, SMTP_HOST_INVALID_MESSAGE],
      ['[smtp.gmail.com]', 587, SMTP_HOST_INVALID_MESSAGE],
      ['[2001:db8::25', 25, SMTP_HOST_INVALID_MESSAGE],
      ['[2001:db8::25]x', 25, SMTP_HOST_INVALID_MESSAGE],
      ['user@smtp.gmail.com', 587, SMTP_HOST_HAS_CREDENTIALS_MESSAGE],
      ['smtp://user:secret@smtp.gmail.com', 587, SMTP_HOST_HAS_CREDENTIALS_MESSAGE],
      ['smtp.gmail.com:465', 587, smtpHostPortMismatchMessage(465, 587)],
      ['https://smtp.gmail.com:25/', 587, smtpHostPortMismatchMessage(25, 587)],
      ['[2001:db8::25]:2525', 25, smtpHostPortMismatchMessage(2525, 25)],
    ]
    for (const [raw, port, error] of refused) {
      it(`refuses ${JSON.stringify(raw)} (port ${port})`, () => {
        expect(normalizeSmtpHost(raw, port)).to.deep.equal({ error })
      })
    }

    it('refuses a hostname longer than DNS allows', () => {
      const long = Array.from({ length: 5 }, () => 'a'.repeat(60)).join('.')
      expect(normalizeSmtpHost(long, 587)).to.deep.equal({ error: SMTP_HOST_INVALID_MESSAGE })
    })

    it('refuses a label longer than 63 characters', () => {
      expect(normalizeSmtpHost(`${'a'.repeat(64)}.example.com`, 587)).to.deep.equal({
        error: SMTP_HOST_INVALID_MESSAGE,
      })
    })

    it('never puts the typed value in an error message', () => {
      const result = normalizeSmtpHost('smtp://alice:hunter2@smtp.example.com', 587)
      expect(JSON.stringify(result)).to.not.include('hunter2')
      expect(JSON.stringify(result)).to.not.include('alice')
    })
  })

  describe('smtpHostForConnecting', () => {
    it('cleans up a stored host that is a URL', () => {
      expect(smtpHostForConnecting('https://smtp.gmail.com/', 587)).to.equal('smtp.gmail.com')
    })

    it('passes on a host it cannot clean up unchanged', () => {
      expect(smtpHostForConnecting('smtp.gmail.com:465', 587)).to.equal('smtp.gmail.com:465')
      expect(smtpHostForConnecting('not a host', 587)).to.equal('not a host')
    })
  })
})
