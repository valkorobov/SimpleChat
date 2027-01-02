// One bounded process per photo. Only the four explicitly selected loaders
// below may see upload bytes. Never let a general-purpose loader probe them.
#include <stdio.h>
#include <string.h>
#include <vips/vips.h>

enum { INVALID = 1, TOO_LARGE = 2 };

static int load(const char *path, const char *ext, VipsImage **source) {
    // Decode the JPEG once in scanline order. Both encoders read from the
    // normalized pixel buffer, so the decoder needs no random-access cache.
    if (!strcmp(ext, ".jpg") || !strcmp(ext, ".jpeg"))
        return vips_jpegload(path, source, "access", VIPS_ACCESS_SEQUENTIAL,
                             "fail_on", VIPS_FAIL_ON_ERROR, NULL);
    if (!strcmp(ext, ".png"))
        return vips_pngload(path, source, "fail_on", VIPS_FAIL_ON_ERROR, NULL);
    if (!strcmp(ext, ".webp"))
        return vips_webpload(path, source, "fail_on", VIPS_FAIL_ON_ERROR, NULL);
    if (!strcmp(ext, ".heic") || !strcmp(ext, ".heif"))
        return vips_heifload(path, source, "fail_on", VIPS_FAIL_ON_ERROR, NULL);
    return -1;
}

static int convert(VipsImage **images, const char *path, const char *ext, gboolean avatar) {
    enum { SOURCE, RGB, SIZED, CONTENT, SMALL, FLAT };
    if (load(path, ext, &images[SOURCE]))
        return INVALID;

    VipsImage *source = images[SOURCE];
    int width = vips_image_get_width(source);
    int height = vips_image_get_height(source);
    if (width < 1 || height < 1 || width > 16384 || height > 16384 ||
        width * height > 50000000)
        return TOO_LARGE;
    if (vips_image_get_n_pages(source) > 1 && !strcmp(ext, ".webp"))
        return INVALID;

    // Apply EXIF orientation once, before the center crop. Do not copy
    // embedded colour profiles or other metadata into either output.
    vips_image_remove(source, VIPS_META_ICC_NAME);
    if (vips_colourspace(source, &images[RGB], VIPS_INTERPRETATION_sRGB, NULL) ||
        vips_thumbnail_image(images[RGB], &images[SIZED], avatar ? 512 : 4096,
            "height", avatar ? 512 : 4096,
            "size", avatar ? VIPS_SIZE_BOTH : VIPS_SIZE_DOWN,
            "crop", avatar ? VIPS_INTERESTING_CENTRE : VIPS_INTERESTING_NONE, NULL))
        return INVALID;

    // Materialize the resized image once. The preview is derived from these
    // pixels before JPEG compression, exactly as with the Pillow worker.
    VipsImage *content = images[CONTENT] = vips_image_copy_memory(images[SIZED]);
    if (!content)
        return INVALID;
    gboolean alpha = vips_image_hasalpha(content);
    // Pillow's JPEG defaults to 4:2:0 even at Q90. libvips otherwise
    // switches to 4:4:4 at high quality, increasing upload sizes.
    if (alpha ? vips_pngsave(content, "image.out", "strip", TRUE,
                             "filter", VIPS_FOREIGN_PNG_FILTER_ALL, NULL)
              : vips_jpegsave(content, "image.out", "Q", 90, "strip", TRUE,
                              "subsample_mode", VIPS_FOREIGN_SUBSAMPLE_ON, NULL))
        return INVALID;
    if (vips_thumbnail_image(content, &images[SMALL], 512, "height", 512,
                            "size", VIPS_SIZE_DOWN, NULL))
        return INVALID;

    VipsImage *preview = images[SMALL];
    if (alpha) {
        VipsArrayDouble *white = vips_array_double_newv(3, 255., 255., 255.);
        int error = vips_flatten(preview, &images[FLAT], "background", white, NULL);
        vips_area_unref((VipsArea *) white);
        if (error)
            return INVALID;
        preview = images[FLAT];
    }
    if (vips_jpegsave(preview, "preview.jpg", "Q", 82, "strip", TRUE, NULL))
        return INVALID;
    printf("{\"width\":%d,\"height\":%d,\"alpha\":%s}\n",
           vips_image_get_width(content), vips_image_get_height(content),
           alpha ? "true" : "false");
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 4 || VIPS_INIT(argv[0]))
        return INVALID;
    vips_concurrency_set(2);
    vips_cache_set_max(0);
    VipsObject *root = VIPS_OBJECT(vips_image_new());
    VipsImage **images = (VipsImage **)vips_object_local_array(root, 6);
    int status = convert(images, argv[1], argv[2], !strcmp(argv[3], "avatar"));
    g_object_unref(root);
    vips_shutdown();
    return status;
}
