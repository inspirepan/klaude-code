import type { ReactNode } from 'react'
import type { MessageImagesOwnerProps } from '../contract/index.ts'
import css from './render-images.module.css'

export function renderImages({ images, align }: MessageImagesOwnerProps): ReactNode {
  if (images.length === 0) return null
  return (
    <div className={css.gallery} data-align={align}>
      {images.map((image, index) => {
        const source = 'attachment' in image ? image.attachment.attachmentId : image.preview.url
        const name = 'attachment' in image ? image.attachment.name : image.preview.name
        return (
          <a
            key={`${index}:${source}`}
            className={css.item}
            href={source}
            target="_blank"
            rel="noreferrer"
            title={name}
          >
            <img className={css.image} src={source} alt={name ?? ''} loading="lazy" />
          </a>
        )
      })}
    </div>
  )
}
